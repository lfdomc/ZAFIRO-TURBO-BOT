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
RUTAS = {
    "a1": {"min": 111, "km": 89.6},
    "p1": {"min": 8, "km": 3.0},
    "p2": {"min": 13, "km": 8.4},
    "p3": {"min": 19, "km": 10.8},
    "p4": {"min": 300, "km": 230.0},
    "h1": {"min": 4, "km": 1.5},
    "r1": {"min": 2, "km": 0.7},
}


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


def test_validar_rutas():
    ids = {"a1", "p1"}
    ok, err = cercanias.validar_rutas({"praia": {"a1": {"min": 111.4, "km": 89.64}, "zz": {"min": 5, "km": 1}, "p1": {"min": 0, "km": 3}}}, ids)
    assert ok == {"praia": {"a1": {"min": 111, "km": 89.6}}}
    assert len(err) == 2
    assert cercanias.validar_rutas(None, ids) == ({}, [])
    assert cercanias.validar_rutas([1], ids)[1]


def test_calcular_bloque_ordena_por_minutos_y_respeta_topes():
    b = cercanias.calcular_bloque(PIN, LUGARES, "2026-12-21", RUTAS)
    assert b["metodo"] == "google_maps" and b["fecha"] == "2026-12-21"
    playas = next(c for c in b["categorias"] if c["id"] == "playa")["items"]
    assert [i["id"] for i in playas] == ["p1", "p2", "p3"]          # por minutos; tope 3 deja fuera la más lejana
    assert playas[0] == {"id": "p1", "nombre": "Lugar p1", "tipo": "", "min": 8, "km": 3.0, "maps": ""}
    # un lugar sin ruta se descarta (no hay respaldo en línea recta)
    sin_p2 = {k: v for k, v in RUTAS.items() if k != "p2"}
    b2 = cercanias.calcular_bloque(PIN, LUGARES, "2026-12-21", sin_p2)
    assert [i["id"] for i in next(c for c in b2["categorias"] if c["id"] == "playa")["items"]] == ["p1", "p3", "p4"]
    assert cercanias.calcular_bloque(PIN, LUGARES, "2026-12-21", None) is None
    assert cercanias.calcular_bloque(PIN, LUGARES, "2026-12-21", {}) is None
    assert cercanias.calcular_bloque({"lat": 0, "lon": 0}, LUGARES, "2026-12-21", RUTAS) is None


def test_formato_de_distancias_y_tiempos():
    assert cercanias._dur(8) == "8 min" and cercanias._dur(111) == "1 h 51 min" and cercanias._dur(120) == "2 h"
    assert cercanias._km(3.0) == "3,0 km" and cercanias._km(0.7) == "700 m" and cercanias._km(89.6) == "89,6 km"


def test_textos_chunks():
    b = cercanias.calcular_bloque(PIN, LUGARES, "2026-12-21", RUTAS)
    textos = cercanias.textos_chunks_propiedad("Casa Praia", b)
    assert any(t.startswith("Casa Praia — Cercanías, playas") and "Lugar p1 a 8 min en carro (3,0 km por carretera)" in t for t in textos)
    assert all("Google Maps" in t for t in textos)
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
    bloque = cercanias.calcular_bloque(PIN, LUGARES, "2026-12-21", RUTAS)
    falso_supabase["props"]["praia"] = {"name": "Casa Praia", "cercanias": bloque}
    r = run(cercanias.responder("¿Qué tan lejos está el aeropuerto de Casa Praia?", "praia"))
    assert "Casa Praia" in r and "Lugar a1 — 1 h 51 min en carro (89,6 km por carretera)" in r and "Google Maps" in r
    assert "Lugar p1" not in r and "línea recta" not in r
    resumen = run(cercanias.responder("qué hay cerca de la casa", "praia"))
    assert "Lugar p1" in resumen and "Lugar h1" in resumen
    # sin palabra de distancia, sin categoría, con "mercadeo" o sin bloque guardado: sigue el flujo normal
    assert run(cercanias.responder("¿hay playa?", "praia")) is None
    assert run(cercanias.responder("¿qué tan lejos queda el check-in?", "praia")) is None
    assert run(cercanias.responder("mercadeo praia playas cerca", "praia")) is None
    # mensaje con otra petición o pregunta a pie: no se contesta solo con la tarjeta de distancias en carro
    huesped = "Hola. Nos interesa reservar tu propiedad. ¿Podrías decirme a qué distancia está la playa a pie? ¿Puedes hacernos una mejor oferta en el precio? Esperamos pagar cerca de 3000 €."
    assert run(cercanias.responder(huesped, "praia")) is None
    assert run(cercanias.responder("¿El hospital queda a pie?", "praia")) is None            # la fórmula a pie es solo de playas
    assert run(cercanias.responder("¿Qué tan lejos está la playa? ¿Y el precio por noche?", "praia")) is None
    assert run(cercanias.responder("¿Qué tan lejos está la playa?", "praia")) is not None  # la pregunta simple sigue con respuesta directa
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
    falso_supabase["config"]["lugaresCercanos"] = {"fecha": "2026-12-21", "lugares": LUGARES, "pines": {"praia": PIN, "sinruta": PIN}, "rutas": {"praia": RUTAS}}
    falso_supabase["props"]["praia"] = {"name": "Casa Praia", "group": "jaco", "zone": "Jacó", "units": []}
    falso_supabase["props"]["sinpin"] = {"name": "Sin pin"}
    falso_supabase["props"]["sinruta"] = {"name": "Sin ruta"}
    resumen = run(cercanias.recalcular_todas())
    assert resumen["propiedades"] == 1 and resumen["sin_pin"] == ["sinpin"] and resumen["sin_rutas"] == ["sinruta"]
    assert resumen["fallidas"] == []
    pid, datos = falso_supabase["upserts"][0]
    assert pid == "praia" and datos["cercanias"]["fecha"] == "2026-12-21" and datos["units"] == []
    assert ("praia", "cercanias") in falso_supabase["borrados"] and (None, "cercanias") in falso_supabase["borrados"]
    assert any(p == "praia" for p, _ in falso_supabase["chunks"]) and any(p is None for p, _ in falso_supabase["chunks"])


def test_recalcular_sin_catalogo(falso_supabase):
    with pytest.raises(ValueError):
        run(cercanias.recalcular_todas())


def test_guardar_catalogo_con_rutas_y_conserva_las_previas(falso_supabase, monkeypatch):
    guardados = []

    async def upsert(clave, valor):
        guardados.append((clave, valor))
        falso_supabase["config"][clave] = valor
        return True

    monkeypatch.setattr(cercanias.supabase_client, "upsert_configuracion_general", upsert)
    cat = {"lugares": LUGARES, "pines": {"praia": PIN}, "rutas": {"praia": RUTAS}, "fecha_rutas": "2026-12-21"}
    g, err = run(cercanias.guardar_catalogo(cat))
    assert not err and g["fecha"] == "2026-12-21" and g["rutas"]["praia"]["a1"] == {"min": 111, "km": 89.6}
    # un JSON viejo sin rutas no las borra
    g2, err2 = run(cercanias.guardar_catalogo({"lugares": LUGARES, "pines": {"praia": PIN}}))
    assert not err2 and g2["rutas"] == g["rutas"] and g2["fecha"] == "2026-12-21"
    # una ruta a un lugar desconocido bloquea todo el guardado
    n = len(guardados)
    g3, err3 = run(cercanias.guardar_catalogo({**cat, "rutas": {"praia": {"nope": {"min": 5, "km": 1}}}}))
    assert err3 and g3 == {} and len(guardados) == n


def test_minutos_a_pie():
    f = cercanias.minutos_a_pie
    assert f(0.2) == 5 and f(0.7) == 10 and f(1.0) == 15 and f(1.2) == 15 and f(2.5) == 30
    assert f(2.6) is None and f(7.5) is None and f(None) is None and f("x") is None and f(-1) is None


def test_playa_a_pie_en_respuesta_y_fragmentos(falso_supabase):
    # playa cercana (1,2 km) y playa lejana (7,5 km)
    bloque = {"fecha": "2027-01-02", "metodo": "google_maps", "pin": PIN, "categorias": [
        {"id": "playa", "etiqueta": "Playas", "items": [
            {"id": "p1", "nombre": "Playa Cerca", "tipo": "", "min": 4, "km": 1.2, "maps": ""},
            {"id": "p2", "nombre": "Playa Lejos", "tipo": "", "min": 15, "km": 7.5, "maps": ""},
        ]},
        {"id": "restaurante", "etiqueta": "Restaurantes populares", "items": [
            {"id": "r1", "nombre": "Rest", "tipo": "", "min": 2, "km": 0.7, "maps": ""},
        ]},
    ]}
    falso_supabase["props"]["praia"] = {"name": "Casa Praia", "cercanias": bloque}
    r = run(cercanias.responder("¿A qué distancia está la playa a pie?", "praia"))
    assert "Playa Cerca — 4 min en carro (1,2 km por carretera), unos 15 min a pie (aprox.)" in r
    assert "Playa Lejos — 15 min en carro (7,5 km por carretera), muy lejos para ir a pie" in r
    assert "Rest" not in r and "estimado a 5 km/h" in r
    # sin pedir a pie, solo se agrega lo caminable
    normal = run(cercanias.responder("¿Qué tan lejos está la playa?", "praia"))
    assert "unos 15 min a pie" in normal and "muy lejos para ir a pie" not in normal
    # mensaje con precio: sigue al flujo normal (Gemini), que tiene los datos en los fragmentos
    assert run(cercanias.responder("¿A cuánto está la playa a pie? ¿Me hacen una oferta en el precio?", "praia")) is None
    chunks = cercanias.textos_chunks_propiedad("Casa Praia", bloque)
    assert "unos 15 min a pie (aprox.)" in chunks[0] and "estimado a 5 km/h" in chunks[0]
    assert "a pie" not in chunks[1]  # restaurantes: sin cálculo a pie
    # bloque del fixture (ninguna playa a menos de 2,5 km)
    lejos = cercanias.textos_chunks_propiedad("Casa X", cercanias.calcular_bloque(PIN, LUGARES, "2027-01-02", RUTAS))
    assert any("Ninguna playa está a distancia caminable" in t for t in lejos)

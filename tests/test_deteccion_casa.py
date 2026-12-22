"""La detección de casa prefiere la propiedad que acierta más palabras de su nombre."""
import asyncio

import pytest

from app import main, supabase_client

NOMBRES = {
    "mar-a-mar-caletas": "Casa Mar a Mar Caletas",
    "ocean-nest-live-jaco": "Ocean Nest · Live Jaco",
    "hermosa-palms": "Hermosa Palms",
    "casa-armonia": "Casa Armonía - Hacienda Pinilla",
    "malinches": "Malinches - Hacienda Pinilla",
    "del-roble": "Lagos de Palma Real - Hacienda Pinilla 241",
}


@pytest.fixture(autouse=True)
def propiedades(monkeypatch):
    async def listar():
        return [{"id": i, "nombre": n, "datos": {"units": []}} for i, n in NOMBRES.items()]

    monkeypatch.setattr(supabase_client, "listar_propiedades_con_datos", listar)


def detectar(texto):
    return asyncio.run(main._detectar_property_y_unidad(texto))


def test_el_nombre_completo_le_gana_a_una_palabra_de_zona():
    assert detectar("A cuantos kilometros queda casa mar a mar caletas de jaco")[0] == "mar-a-mar-caletas"
    assert detectar("Hermosa Palms está ubicada en Jaco ?")[0] == "hermosa-palms"


def test_una_sola_palabra_de_zona_sigue_siendo_valida_si_es_la_unica_coincidencia():
    assert detectar("qué hay cerca de live")[0] == "ocean-nest-live-jaco"


def test_un_empate_real_sigue_siendo_ambiguo():
    pid, uid, ambiguas = detectar("Hacienda Pinilla")
    assert pid is None and set(ambiguas) == {NOMBRES["casa-armonia"], NOMBRES["malinches"], NOMBRES["del-roble"]}


def test_mas_palabras_acertadas_desempata_entre_casas_de_la_misma_zona():
    assert detectar("Hacienda Pinilla 241 llegada anticipada")[0] == "del-roble"


def test_error_de_escritura_con_una_letra_de_menos(monkeypatch):
    async def listar():
        return [
            {"id": "urban-escalante", "nombre": "Urban Escalante", "datos": {"units": []}},
            {"id": "praia", "nombre": "Casa Praia", "datos": {"units": []}},
            {"id": "malinches", "nombre": "Malinches - Hacienda Pinilla", "datos": {"units": []}},
        ]

    monkeypatch.setattr(supabase_client, "listar_propiedades_con_datos", listar)
    assert detectar("Cómo pagar un Parqueo adicional en urbn")[0] == "urban-escalante"
    assert detectar("precio del parqueo para pagar")[0] is None  # palabras comunes no se confunden con una casa
    assert detectar("Qué velocidad de internet tiene Praia?")[0] == "praia"

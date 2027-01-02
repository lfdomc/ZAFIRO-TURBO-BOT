"""
Lugares cercanos a cada propiedad (aeropuertos, parques nacionales, playas,
salud pública y privada, restaurantes populares).

Piezas:
- Catálogo de lugares fijos + pin de cada propiedad: se guarda en
  `configuracion_general` (clave `lugaresCercanos`), sin cambios de esquema.
- Rutas en carro (minutos y km por carretera) de cada propiedad a cada lugar,
  consultadas una sola vez en Google Maps y guardadas junto al catálogo
  (`rutas`). Un lugar sin ruta calculable se descarta: la distancia en línea
  recta no se usa para responder.
- Bloque `cercanias` dentro de `properties.datos`: los más cercanos de cada
  categoría por tiempo en carro, con sus minutos y km por carretera.
- Fragmentos en `knowledge_chunks` (categoria "cercanias") para que la
  búsqueda semántica de Sofía los encuentre.
- Respuesta directa en Telegram (sin Gemini) a preguntas de distancia,
  para que el número salga exacto y no reescrito por el modelo.
"""
import logging
import math
import re
import unicodedata
from datetime import datetime, timezone

from app import gemini_client, supabase_client

logger = logging.getLogger("cercanias")

CLAVE_CONFIG = "lugaresCercanos"
CATEGORIA_CHUNK = "cercanias"
METODO = "google_maps"

# (id, etiqueta, cuántos se guardan por propiedad)
CATEGORIAS = (
    ("aeropuerto", "Aeropuertos", 4),
    ("parque", "Parques nacionales", 3),
    ("playa", "Playas", 3),
    ("hospital_publico", "Salud pública (CCSS)", 3),
    ("hospital_privado", "Salud privada", 3),
    ("restaurante", "Restaurantes populares", 5),
)
ETIQUETAS = {c: e for c, e, _ in CATEGORIAS}
TOPES = {c: n for c, _, n in CATEGORIAS}
EMOJIS = {
    "aeropuerto": "✈️", "parque": "🌳", "playa": "🏖️",
    "hospital_publico": "🏥", "hospital_privado": "🏥", "restaurante": "🍽️",
}
ZONAS = {
    "jaco": "Jacó, Herradura y Playa Hermosa",
    "guanacaste": "Guanacaste (Hacienda Pinilla, Tamarindo y Playa Avellanas)",
    "nosara": "Nosara",
    "sanjose": "San José",
}

# A pie (solo playas): estimado sobre la distancia por carretera a paso de 5 km/h, redondeado a 5 min.
# Pasado MAX_KM_A_PIE (unos 30 min caminando) se dice que no es caminable. Es una estimación: el camino real
# (senderos, cuestas, sin acera) puede ser distinto.
VELOCIDAD_A_PIE_KMH = 5.0
MAX_KM_A_PIE = 2.5

# Costa Rica continental: rechaza coordenadas con los signos o el orden mal.
LAT_MIN, LAT_MAX = 8.0, 11.3
LON_MIN, LON_MAX = -86.0, -82.5


# ------------------------------------------------------------
# Cálculo
# ------------------------------------------------------------

def haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Distancia en línea recta (km) entre dos puntos (lat, lon)."""
    radio = 6371.0088
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dp = p2 - p1
    dl = math.radians(b[1] - a[1])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * radio * math.asin(math.sqrt(h))


def _numero(v) -> float | None:
    if isinstance(v, bool):
        return None
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def _en_costa_rica(lat, lon) -> bool:
    return lat is not None and lon is not None and LAT_MIN <= lat <= LAT_MAX and LON_MIN <= lon <= LON_MAX


def validar_catalogo(catalogo: dict) -> tuple[list[dict], list[str]]:
    """Devuelve (lugares válidos, errores). Un lugar con `verificado: false`
    se descarta sin error (así se puede apartar uno dudoso sin borrarlo)."""
    errores: list[str] = []
    validos: list[dict] = []
    ids: set[str] = set()
    for i, l in enumerate((catalogo or {}).get("lugares") or []):
        if not isinstance(l, dict):
            errores.append(f"lugar #{i}: no es un objeto")
            continue
        lid = str(l.get("id") or "").strip()
        nombre = str(l.get("nombre") or "").strip()
        categoria = l.get("categoria")
        lat, lon = _numero(l.get("lat")), _numero(l.get("lon"))
        if not lid or not nombre:
            errores.append(f"lugar #{i}: falta id o nombre")
        elif lid in ids:
            errores.append(f"{lid}: id repetido")
        elif categoria not in ETIQUETAS:
            errores.append(f"{lid}: categoría inválida ({categoria})")
        elif not _en_costa_rica(lat, lon):
            errores.append(f"{lid}: coordenadas fuera de Costa Rica ({l.get('lat')}, {l.get('lon')})")
        else:
            ids.add(lid)
            if l.get("verificado") is False:
                continue
            validos.append({
                "id": lid, "nombre": nombre, "categoria": categoria,
                "tipo": str(l.get("tipo") or ""), "zona": str(l.get("zona") or "general"),
                "lat": lat, "lon": lon, "maps_url": str(l.get("maps_url") or ""),
                "nota": str(l.get("nota") or ""), "verificado": True,
            })
    return validos, errores


def validar_pines(pines) -> tuple[dict[str, dict], list[str]]:
    """pines = {property_id: {lat, lon}} -> (pines válidos, errores)."""
    validos: dict[str, dict] = {}
    errores: list[str] = []
    if not isinstance(pines, dict):
        return validos, ["'pines' no es un objeto {property_id: {lat, lon}}"]
    for pid, p in pines.items():
        lat = _numero((p or {}).get("lat")) if isinstance(p, dict) else None
        lon = _numero((p or {}).get("lon")) if isinstance(p, dict) else None
        if _en_costa_rica(lat, lon):
            validos[str(pid)] = {"lat": lat, "lon": lon}
        else:
            errores.append(f"pin de {pid}: coordenadas inválidas")
    return validos, errores


def validar_rutas(rutas, ids_lugares: set[str]) -> tuple[dict[str, dict[str, dict]], list[str]]:
    """rutas = {property_id: {lugar_id: {min, km}}} -> (válidas, errores).
    Una ruta con valores no positivos o de un lugar desconocido es un error
    (no se descarta en silencio: lo más probable es un dato mal copiado)."""
    validas: dict[str, dict[str, dict]] = {}
    errores: list[str] = []
    if rutas in (None, {}):
        return validas, errores
    if not isinstance(rutas, dict):
        return validas, ["'rutas' no es un objeto {property_id: {lugar_id: {min, km}}}"]
    for pid, por_lugar in rutas.items():
        if not isinstance(por_lugar, dict):
            errores.append(f"rutas de {pid}: no es un objeto")
            continue
        for lid, r in por_lugar.items():
            minutos = _numero((r or {}).get("min")) if isinstance(r, dict) else None
            km = _numero((r or {}).get("km")) if isinstance(r, dict) else None
            if lid not in ids_lugares:
                errores.append(f"ruta {pid}/{lid}: lugar desconocido")
            elif not minutos or minutos <= 0 or not km or km <= 0:
                errores.append(f"ruta {pid}/{lid}: minutos o km inválidos")
            else:
                validas.setdefault(str(pid), {})[lid] = {"min": int(round(minutos)), "km": round(km, 2) if km < 1 else round(km, 1)}
    return validas, errores


def calcular_bloque(pin: dict, lugares: list[dict], fecha: str | None = None,
                    rutas: dict[str, dict] | None = None) -> dict | None:
    """Bloque `cercanias` de una propiedad: por categoría, los lugares con ruta
    en carro conocida, del más corto al más largo en minutos. None si el pin no
    sirve o no hay ninguna ruta (no se inventan distancias en línea recta)."""
    lat, lon = _numero((pin or {}).get("lat")), _numero((pin or {}).get("lon"))
    if not _en_costa_rica(lat, lon) or not rutas:
        return None
    categorias = []
    for cid, etiqueta, tope in CATEGORIAS:
        con_ruta = sorted(
            ((rutas[l["id"]], l) for l in lugares if l.get("categoria") == cid and l["id"] in rutas),
            key=lambda x: (x[0]["min"], x[0]["km"]),
        )[:tope]
        if con_ruta:
            categorias.append({
                "id": cid, "etiqueta": etiqueta,
                "items": [
                    {"id": l["id"], "nombre": l["nombre"], "tipo": l.get("tipo", ""),
                     "min": r["min"], "km": r["km"], "maps": l.get("maps_url", "")}
                    for r, l in con_ruta
                ],
            })
    if not categorias:
        return None
    return {
        "fecha": fecha or datetime.now(timezone.utc).date().isoformat(),
        "metodo": METODO,
        "pin": {"lat": lat, "lon": lon},
        "categorias": categorias,
    }


# ------------------------------------------------------------
# Texto (fragmentos y respuestas)
# ------------------------------------------------------------

def _km(v) -> str:
    """Distancia legible: menos de 1 km en metros ("700 m"), si no "3,0 km"."""
    v = float(v)
    if v < 1:
        return f"{int(round(v * 1000))} m"
    return f"{v:.1f}".replace(".", ",") + " km"


def _dur(minutos) -> str:
    m = int(minutos)
    if m < 60:
        return f"{m} min"
    h, r = divmod(m, 60)
    return f"{h} h" if r == 0 else f"{h} h {r} min"


def minutos_a_pie(km) -> int | None:
    """Minutos caminando (aprox.) para una distancia por carretera, o None si es demasiado lejos para ir a pie."""
    try:
        km = float(km)
    except (TypeError, ValueError):
        return None
    if km < 0 or km > MAX_KM_A_PIE:
        return None
    return max(5, int(math.ceil(km / VELOCIDAD_A_PIE_KMH * 60 / 5) * 5))


def _item(i: dict, playa: bool = False, a_pie: bool = False) -> str:
    """Texto de un lugar. En playas agrega los minutos a pie si es caminable; con a_pie=True
    dice también cuando no lo es."""
    txt = f"{_dur(i['min'])} en carro ({_km(i['km'])} por carretera)"
    if playa:
        m = minutos_a_pie(i["km"])
        if m is not None:
            txt += f", unos {_dur(m)} a pie (aprox.)"
        elif a_pie:
            txt += ", muy lejos para ir a pie"
    return txt


def textos_chunks_propiedad(nombre: str, bloque: dict | None) -> list[str]:
    textos = []
    for cat in (bloque or {}).get("categorias") or []:
        items = cat.get("items") or []
        if not items:
            continue
        playa = cat.get("id") == "playa"
        lista = "; ".join(f"{i['nombre']} a {_item(i, playa)}" for i in items)
        texto = (
            f"{nombre} — Cercanías, {cat.get('etiqueta', '').lower()} (tiempo en carro y distancia por "
            f"carretera desde la propiedad, según Google Maps, con tráfico típico): {lista}"
        )
        if playa:
            if any(minutos_a_pie(i["km"]) is not None for i in items):
                texto += ". Los minutos a pie son un estimado a 5 km/h sobre la distancia por carretera."
            else:
                texto += f". Ninguna playa está a distancia caminable (todas a más de {_km(MAX_KM_A_PIE)} por carretera): se llega en carro."
        textos.append(texto)
    return textos


def _lugares_de_zona(lugares: list[dict], zona: str, categoria: str) -> list[dict]:
    return [
        l for l in lugares
        if l.get("categoria") == categoria and (l.get("zona") == zona or (l.get("zona") == "general" and categoria == "aeropuerto"))
    ]


def textos_chunks_zona(lugares: list[dict]) -> list[str]:
    textos = []
    for zona, nombre_zona in ZONAS.items():
        for cid, etiqueta, _ in CATEGORIAS:
            grupo = _lugares_de_zona(lugares, zona, cid)
            if grupo:
                textos.append(f"Zona {nombre_zona} — {etiqueta}: " + "; ".join(l["nombre"] for l in grupo))
    return textos


# ------------------------------------------------------------
# Indexación (knowledge_chunks)
# ------------------------------------------------------------

async def _insertar(texto: str, property_id: str | None) -> None:
    embedding = await gemini_client.generar_embedding(texto)
    if not embedding:
        logger.warning(f"Sin embedding para cercanías: {texto[:60]}...")
        return
    ok = await supabase_client.insertar_chunk(
        contenido=texto, embedding=embedding, categoria=CATEGORIA_CHUNK,
        property_id=property_id, unit_id=None, idioma="es", audiencia="admin",
    )
    if not ok:
        logger.warning(f"Falló insertando chunk de cercanías: {texto[:60]}...")


async def indexar_propiedad(property_id: str, nombre: str, bloque: dict | None) -> int:
    """Inserta los fragmentos de cercanías de una propiedad. NO borra los
    anteriores (guardar_y_reindexar_property ya limpió todo)."""
    textos = textos_chunks_propiedad(nombre, bloque)
    for t in textos:
        await _insertar(t, property_id)
    return len(textos)


async def reindexar_propiedad(property_id: str, nombre: str, bloque: dict | None) -> int:
    await supabase_client.borrar_chunks_por_categoria(property_id, CATEGORIA_CHUNK)
    return await indexar_propiedad(property_id, nombre, bloque)


async def indexar_zonas(lugares: list[dict]) -> int:
    """Fragmentos por zona (property_id nulo). NO borra: reindexar_general
    ya limpió los globales; reindexar_zonas borra solo los de cercanías."""
    textos = textos_chunks_zona(lugares)
    for t in textos:
        await _insertar(t, None)
    return len(textos)


async def reindexar_zonas(lugares: list[dict]) -> int:
    await supabase_client.borrar_chunks_por_categoria(None, CATEGORIA_CHUNK)
    return await indexar_zonas(lugares)


async def obtener_catalogo_guardado() -> dict:
    cat = await supabase_client.obtener_configuracion_general(CLAVE_CONFIG, default=None)
    return cat if isinstance(cat, dict) else {}


async def guardar_catalogo(catalogo: dict) -> tuple[dict, list[str]]:
    """Valida y guarda el catálogo + pines en configuracion_general.
    Devuelve (lo guardado, errores). Con errores no guarda nada."""
    lugares, err_l = validar_catalogo(catalogo)
    pines, err_p = validar_pines((catalogo or {}).get("pines") or {})
    # Si el JSON no trae rutas se conservan las ya guardadas (un JSON viejo no las borra).
    previas = await obtener_catalogo_guardado()
    crudas = (catalogo or {}).get("rutas")
    rutas, err_r = validar_rutas(crudas if crudas else previas.get("rutas"), {l["id"] for l in lugares})
    errores = err_l + err_p + err_r
    if errores or not lugares:
        return {}, errores or ["El catálogo no tiene lugares."]
    guardado = {
        "fecha": str(((catalogo or {}).get("fecha_rutas") if crudas else previas.get("fecha"))
                     or datetime.now(timezone.utc).date().isoformat()),
        "lugares": lugares,
        "pines": pines,
        "rutas": rutas,
    }
    if not await supabase_client.upsert_configuracion_general(CLAVE_CONFIG, guardado):
        return {}, ["No se pudo guardar el catálogo en Supabase."]
    return guardado, []


ESTADO = {"corriendo": False, "mensaje": "", "resumen": None, "error": None}


async def recalcular_todas() -> dict:
    """Recalcula `datos.cercanias` de todas las propiedades con pin y regenera
    solo sus fragmentos de cercanías (no toca el resto del índice)."""
    cat = await obtener_catalogo_guardado()
    lugares, _ = validar_catalogo(cat)
    pines = cat.get("pines") or {}
    rutas = cat.get("rutas") or {}
    if not lugares or not pines:
        raise ValueError("No hay catálogo de lugares guardado; importalo primero.")
    resumen = {"propiedades": 0, "sin_pin": [], "sin_rutas": [], "fallidas": [], "chunks": 0}
    for fila in await supabase_client.listar_propiedades_con_datos():
        pid, nombre = fila["id"], fila["nombre"]
        pin = pines.get(pid)
        if not pin:
            resumen["sin_pin"].append(pid)
            continue
        bloque = calcular_bloque(pin, lugares, cat.get("fecha"), rutas.get(pid))
        if not bloque:
            resumen["sin_rutas"].append(pid)
            continue
        datos = dict(fila.get("datos") or {})
        datos["cercanias"] = bloque
        ok = await supabase_client.upsert_property(
            pid, nombre, datos.get("group"), datos.get("zone") or fila.get("zona"), datos.get("owner"), datos
        )
        if not ok:
            resumen["fallidas"].append(pid)
            continue
        resumen["chunks"] += await reindexar_propiedad(pid, nombre, bloque)
        resumen["propiedades"] += 1
    resumen["chunks"] += await reindexar_zonas(lugares)
    return resumen


# ------------------------------------------------------------
# Telegram: respuesta directa a preguntas de distancia / lugares cercanos
# ------------------------------------------------------------

def _norm(texto: str) -> str:
    texto = unicodedata.normalize("NFD", (texto or "").lower())
    texto = "".join(c for c in texto if unicodedata.category(c) != "Mn")
    texto = re.sub(r"[^a-z0-9\s]", " ", texto)
    return re.sub(r"\s+", " ", texto).strip()


_PAL_DISTANCIA = re.compile(r"\b(km|kms|kilometro|kilometros|lejos|distancia|cerca|cercano|cercana|cercanos|cercanas|alrededores)\b")
_FRASE_RESUMEN = re.compile(r"\b(que hay cerca|lugares cercanos|que hay por aqui|que hay alrededor|que hay por la zona)\b")
_PAL_CATEGORIA = {
    "aeropuerto": re.compile(r"\b(aeropuerto|aeropuertos|sjo|lir)\b"),
    "parque": re.compile(r"\b(parque|parques)\b"),
    "playa": re.compile(r"\b(playa|playas)\b"),
    "salud": re.compile(r"\b(hospital|hospitales|clinica|clinicas|ebais|medico|doctor|emergencia|emergencias)\b"),
    "restaurante": re.compile(r"\b(restaurante|restaurantes|comer|cenar|almorzar|desayunar|comida)\b"),
}
_CATEGORIAS_DE = {
    "aeropuerto": ["aeropuerto"], "parque": ["parque"], "playa": ["playa"],
    "salud": ["hospital_publico", "hospital_privado"], "restaurante": ["restaurante"],
}
_PAL_ZONA = {
    "jaco": re.compile(r"\b(jaco|herradura|tarcoles|hermosa|los suenos|quebrada ganado)\b"),
    "guanacaste": re.compile(r"\b(tamarindo|avellanas|langosta|pinilla|guanacaste|playa negra)\b"),
    "nosara": re.compile(r"\b(nosara|guiones|pelada|garza)\b"),
    "sanjose": re.compile(r"\b(san jose|escalante|rohrmoser|escazu)\b"),
}


# Si el mensaje trae además otra petición (precio, rebaja, reserva...) o más de una pregunta, la tarjeta de distancias
# no alcanza: se deja pasar al flujo normal para que se conteste todo el mensaje.
_OTRO_TEMA = re.compile(
    r"\b(precio|precios|oferta|ofertas|descuento|descuentos|rebaja|rebajas|tarifa|tarifas|costo|costos|cotizacion|pagar|total|euro|euros|dolar|dolares|reservar|reserva|disponibilidad|disponible)\b"
)
_A_PIE = re.compile(r"\b(a pie|caminando|caminar|andando|caminata)\b")


def _pide_algo_mas(texto: str) -> bool:
    n = _norm(texto)
    return bool(_OTRO_TEMA.search(n) or re.search(r"[$€£]", texto or "") or (texto or "").count("?") > 1)


def interpretar(texto: str) -> dict:
    """Qué pide el mensaje: categorías de lugares, si trae palabra de
    distancia, si pide un resumen general y a qué zona se refiere."""
    n = _norm(texto)
    cats: list[str] = []
    for clave, rx in _PAL_CATEGORIA.items():
        if rx.search(n):
            cats += [c for c in _CATEGORIAS_DE[clave] if c not in cats]
    zonas = [z for z, rx in _PAL_ZONA.items() if rx.search(n)]
    return {
        "mercadeo": "mercadeo" in n.split(),
        "categorias": cats,
        "distancia": bool(_PAL_DISTANCIA.search(n)),
        "a_pie": bool(_A_PIE.search(n)),
        "resumen": bool(_FRASE_RESUMEN.search(n)),
        "zona": zonas[0] if len(zonas) == 1 else None,
    }


_AVISO = "Tiempo en carro y distancia por carretera según Google Maps, con tráfico típico; pueden variar con el tráfico y el clima."


def formatear_propiedad(nombre: str, bloque: dict, categorias: list[str] | None, resumen: bool = False, a_pie: bool = False) -> str | None:
    cats = [c for c in (bloque.get("categorias") or []) if not categorias or c.get("id") in categorias]
    if not cats:
        return None
    lineas = [f"📍 {nombre} — lugares cercanos", ""]
    for c in cats:
        items = c.get("items") or []
        if resumen and not categorias:
            items = items[:2]
        if not items:
            continue
        playa = c.get("id") == "playa"
        lineas.append(f"{EMOJIS.get(c.get('id'), '•')} {c.get('etiqueta', '')}")
        lineas += [f"• {i['nombre']} — {_item(i, playa, a_pie)}" for i in items]
        lineas.append("")
    lineas.append(f"ℹ️ {_AVISO}")
    if any(c.get("id") == "playa" for c in cats):
        lineas.append(f"🚶 Los minutos a pie son un estimado a {VELOCIDAD_A_PIE_KMH:g} km/h sobre la distancia por carretera (solo se calculan hasta {_km(MAX_KM_A_PIE)}); el camino real puede variar.")
    return "\n".join(lineas)


def formatear_zona(zona: str, categorias: list[str], lugares: list[dict]) -> str | None:
    lineas = [f"📍 {ZONAS[zona]}", ""]
    hay = False
    for cid in categorias:
        grupo = _lugares_de_zona(lugares, zona, cid)
        if not grupo:
            continue
        hay = True
        lineas.append(f"{EMOJIS.get(cid, '•')} {ETIQUETAS[cid]}")
        lineas += [f"• {l['nombre']}" + (f" ({l['nota']})" if l.get("nota") else "") for l in grupo]
        lineas.append("")
    if not hay:
        return None
    lineas.append("ℹ️ Para saber la distancia desde una casa, preguntá nombrando la propiedad (ej. “qué tan lejos está el hospital de Casa Praia”).")
    return "\n".join(lineas)


async def responder(texto: str, property_id: str | None, propiedades_ambiguas: list[str] | None = None) -> str | None:
    """Devuelve la respuesta directa, o None para que siga el flujo normal
    (búsqueda semántica + Gemini). Ante cualquier duda devuelve None."""
    q = interpretar(texto)
    if q["mercadeo"] or _pide_algo_mas(texto):
        return None
    if q["a_pie"] and q["categorias"] != ["playa"]:
        return None  # la fórmula a pie solo existe para playas; lo demás sigue al flujo normal
    if property_id:
        pide = (q["categorias"] and (q["distancia"] or q["a_pie"])) or q["resumen"]
        if not pide:
            return None
        datos = await supabase_client.obtener_property(property_id)
        bloque = (datos or {}).get("cercanias")
        if not isinstance(bloque, dict):
            return None
        return formatear_propiedad((datos or {}).get("name") or property_id, bloque, q["categorias"], q["resumen"], q["a_pie"])
    if propiedades_ambiguas or not (q["categorias"] and q["zona"]):
        return None
    lugares, _ = validar_catalogo(await obtener_catalogo_guardado())
    if not lugares:
        return None
    return formatear_zona(q["zona"], q["categorias"], lugares)

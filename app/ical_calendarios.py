"""
Multicalendario de reservas a partir de enlaces iCal (Airbnb, Booking, VRBO...).

Cada casa puede tener uno o más enlaces iCal guardados en `calendarios_ical`. El backend
los lee cada pocas horas (y con el botón "Actualizar ahora"), normaliza los eventos y el
panel los dibuja en una sola vista: una fila por casa.

Qué trae un iCal de Airbnb (y qué no):
  - "Reserved"               -> reserva confirmada. La descripción trae el enlace a la
                                reserva y los últimos 4 dígitos del teléfono. NO trae el nombre.
  - "Airbnb (Not available)" -> bloqueo (dueño, otra plataforma, reglas de anticipación...).
  - DTEND es exclusivo: la salida es el día de DTEND (una noche = DTSTART d, DTEND d+1).

Seguridad: el enlace es una llave de lectura del calendario. Vive solo en esta tabla, los
endpoints exigen X-Admin-Key y nunca lo devuelven completo (solo una versión enmascarada).
"""
import asyncio
import secrets
import os
import ipaddress
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import StreamingResponse

from app import supabase_client

logger = logging.getLogger("ical_calendarios")
router = APIRouter()

INTERVALO_HORAS = 3
DIAS_CONSERVAR = 7  # lo que ya terminó hace más de esto se borra (eventos guardados y marcas de entradas)
MAX_BYTES = 2_000_000
ORIGENES_VALIDOS = {"Airbnb", "Booking", "VRBO", "Directa", "Otro"}

_estado: dict = {"corriendo": False, "total": 0, "hechos": 0, "con_error": 0, "terminado_en": None}
_tarea_bucle: asyncio.Task | None = None


# ------------------------------------------------------------
# Parser iCal (solo lo que hace falta: VEVENT con fechas, resumen, uid, descripción)
# ------------------------------------------------------------

def _desdoblar(texto: str) -> list[str]:
    """RFC 5545: una línea que empieza con espacio o tab continúa la anterior."""
    lineas: list[str] = []
    for cruda in texto.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if cruda[:1] in (" ", "\t") and lineas:
            lineas[-1] += cruda[1:]
        else:
            lineas.append(cruda)
    return lineas


def _desescapar(valor: str) -> str:
    return (valor.replace("\\n", "\n").replace("\\N", "\n")
            .replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\"))


def _fecha(valor: str) -> str | None:
    """'20261230' o '20261230T150000Z' -> '2026-12-30'. None si no se entiende."""
    m = re.match(r"^(\d{4})(\d{2})(\d{2})", valor.strip())
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    except ValueError:
        return None


def _clasificar(resumen: str) -> str:
    r = (resumen or "").lower()
    if "not available" in r or "blocked" in r or "closed" in r or "bloque" in r:
        return "bloqueo"
    return "reserva"


def parsear_ical(texto: str) -> list[dict]:
    """Devuelve eventos normalizados: {uid, inicio, fin, tipo, resumen, reserva_url, telefono_ult4}.
    `fin` es la fecha de salida (exclusiva, como en iCal). Ignora eventos sin fechas válidas."""
    eventos: list[dict] = []
    actual: dict | None = None
    for linea in _desdoblar(texto):
        if linea.strip().upper() == "BEGIN:VEVENT":
            actual = {}
            continue
        if linea.strip().upper() == "END:VEVENT":
            if actual is not None:
                ev = _normalizar_evento(actual)
                if ev:
                    eventos.append(ev)
            actual = None
            continue
        if actual is None or ":" not in linea:
            continue
        clave, valor = linea.split(":", 1)
        nombre = clave.split(";", 1)[0].upper()
        if nombre in ("DTSTART", "DTEND", "SUMMARY", "UID", "DESCRIPTION"):
            actual[nombre] = valor
    return eventos


def _normalizar_evento(crudo: dict) -> dict | None:
    inicio = _fecha(crudo.get("DTSTART", ""))
    if not inicio:
        return None
    fin = _fecha(crudo.get("DTEND", ""))
    if not fin or fin <= inicio:
        fin = (date.fromisoformat(inicio) + timedelta(days=1)).isoformat()
    resumen = _desescapar(crudo.get("SUMMARY", "")).strip()
    descripcion = _desescapar(crudo.get("DESCRIPTION", ""))
    url = re.search(r"https?://\S+", descripcion)
    tel = re.search(r"Last 4 Digits\)\s*:\s*(\d{4})", descripcion)
    return {
        "uid": crudo.get("UID", "").strip() or f"{inicio}_{fin}_{resumen}",
        "inicio": inicio,
        "fin": fin,
        "tipo": _clasificar(resumen),
        "resumen": resumen,
        "reserva_url": url.group(0).rstrip(".,;") if url else None,
        "telefono_ult4": tel.group(1) if tel else None,
    }


# ------------------------------------------------------------
# Validación del enlace (evita que el backend lea direcciones internas)
# ------------------------------------------------------------

def validar_url(url: str) -> str:
    """Devuelve la URL limpia o levanta ValueError con el motivo."""
    url = (url or "").strip()
    p = urlparse(url)
    if p.scheme != "https" or not p.hostname:
        raise ValueError("El enlace debe empezar con https://")
    host = p.hostname.lower()
    if host == "localhost" or host.endswith((".local", ".internal", ".localhost")) or "." not in host:
        raise ValueError("Ese enlace no es una dirección pública.")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        raise ValueError("Usá el enlace con nombre de sitio, no una dirección IP.")
    return url


def enmascarar_url(url: str) -> str:
    p = urlparse(url)
    ruta = p.path or ""
    cola = ruta[-6:] if len(ruta) > 6 else ruta
    return f"{p.hostname}/…{cola}"


# ------------------------------------------------------------
# Lectura y sincronización
# ------------------------------------------------------------

async def _descargar(url: str) -> str:
    async with httpx.AsyncClient(timeout=25.0, follow_redirects=True, max_redirects=3) as client:
        resp = await client.get(url, headers={"User-Agent": "ZafiroCalendarSync/1.0"})
    if resp.status_code != 200:
        raise RuntimeError(f"El sitio respondió HTTP {resp.status_code}")
    if len(resp.content) > MAX_BYTES:
        raise RuntimeError("El calendario es demasiado grande.")
    texto = resp.text
    if "BEGIN:VCALENDAR" not in texto.upper():
        raise RuntimeError("El enlace no devolvió un calendario iCal.")
    return texto


def _hoy() -> date:
    return date.today()


def podar_eventos(eventos: list[dict], hoy: date | None = None) -> list[dict]:
    """Quita los eventos que terminaron hace más de DIAS_CONSERVAR días. Los futuros y los recientes se conservan."""
    limite = ((hoy or _hoy()) - timedelta(days=DIAS_CONSERVAR)).isoformat()
    return [e for e in eventos if str(e.get("fin") or "9999-12-31") >= limite]


async def sincronizar_calendario(fila: dict) -> dict:
    """Lee un calendario y guarda el resultado. Si falla, conserva los eventos anteriores
    y deja el motivo en `ultimo_error`. Devuelve {'ok': bool, 'eventos': n, 'error': str|None}."""
    ahora = datetime.now(timezone.utc).isoformat()
    try:
        eventos = podar_eventos(parsear_ical(await _descargar(fila["url"])))
    except Exception as e:
        motivo = str(e)[:300] or e.__class__.__name__
        logger.warning(f"No se pudo leer el calendario {fila.get('id')}: {motivo}")
        await supabase_client.actualizar_calendario_ical(fila["id"], {"ultimo_error": motivo, "ultima_lectura": ahora})
        return {"ok": False, "eventos": len(fila.get("eventos") or []), "error": motivo}
    await supabase_client.actualizar_calendario_ical(
        fila["id"], {"eventos": eventos, "ultima_lectura": ahora, "ultimo_error": None},
    )
    return {"ok": True, "eventos": len(eventos), "error": None}


async def sincronizar_todos() -> dict:
    """Lee todos los calendarios activos (de a uno, para no saturar al sitio)."""
    if _estado["corriendo"]:
        return dict(_estado)
    _estado.update(corriendo=True, total=0, hechos=0, con_error=0)
    try:
        filas = await supabase_client.listar_calendarios_ical(solo_activos=True) or []
        _estado["total"] = len(filas)
        await supabase_client.borrar_entradas_hechas_antes((_hoy() - timedelta(days=DIAS_CONSERVAR)).isoformat())
        for fila in filas:
            r = await sincronizar_calendario(fila)
            _estado["hechos"] += 1
            if not r["ok"]:
                _estado["con_error"] += 1
            await asyncio.sleep(0.5)
    except Exception as e:
        logger.error(f"Fallo sincronizando calendarios: {e}")
    finally:
        _estado["corriendo"] = False
        _estado["terminado_en"] = datetime.now(timezone.utc).isoformat()
    return dict(_estado)


async def _bucle():
    await asyncio.sleep(60)  # deja que el arranque termine antes de la primera lectura
    while True:
        try:
            await sincronizar_todos()
        except Exception as e:
            logger.error(f"Fallo en el ciclo de calendarios: {e}")
        await asyncio.sleep(INTERVALO_HORAS * 3600)


def iniciar_bucle() -> None:
    """Se llama una vez al arrancar el servidor."""
    global _tarea_bucle
    if _tarea_bucle is None or _tarea_bucle.done():
        _tarea_bucle = asyncio.get_running_loop().create_task(_bucle())


# ------------------------------------------------------------
# Foto de Zafiro PM (para las casas que no tienen enlace iCal)
# ------------------------------------------------------------
# Nombre de la casa en el portal de Zafiro PM -> (property_id, unit_id) del panel.
# Casa Calma y Nosara Estates 32-S no tienen equivalente en el panel todavía.
EQUIVALENCIAS_ZAFIRO: dict[str, tuple[str, str]] = {
    "Ocean Nest · Live Jaco": ("ocean-nest-live-jaco", "ocean-nest-1801"),
    "Casa Lévita + Studio": ("nosara-estates", "levita"),
    "Casa Levita": ("nosara-estates", "levita"),
    "Hermosa Palms Zafiro": ("hermosa-palms", "u23b"),
    "Hermosa Palms - 23A": ("hermosa-palms", "u23a"),
    "Hacienda Pinilla 241": ("del-roble", "roble-241"),
    "Praia 37 · 2BR": ("praia", "praia37"),
    "Praia 38 · 2BR": ("praia", "praia38"),
    "Praia 40 · 2BR": ("praia", "praia40"),
    "Praia 41 · 2BR": ("praia", "praia41"),
    "Praia 42 · 2BR": ("praia", "praia42"),
    "Praia 43 · 3BR": ("praia", "praia43"),
    "Casa Malinches 26A": ("malinches", "malinches-26a"),
    "Casa Oasis Apto #1": ("villa-verde", "oasis1"),
    "Casa Oasis Apto #2": ("villa-verde", "oasis2"),
    "Casa Oasis Apto #3": ("villa-verde", "oasis3"),
    "Casa Oasis Apto #4": ("villa-verde", "oasis4"),
    "Casa Providencia": ("casa-providencia", "providencia-main"),
    "Casa Armonía · Las Brisas 58": ("casa-armonia", "armonia"),
    "Casa Celeste": ("arenas", "arenas-celeste"),
    "Casa Mistica": ("casa-mistica", "barca5"),
    "Heavenly Highlands": ("farmstay", "farmstay-main"),
    "Casa Paradise Maramar": ("mar-a-mar-caletas", "mar-a-mar-703b"),
    "Mountain & City View": ("urban-escalante", "u2307"),
    "The Gourmet Terrace & Coffee": ("urban-escalante", "u1208b"),
    "Volcano & Sunset Views": ("urban-escalante", "u1411"),
    "Skyhome Mountain & Park": ("qbo", "u1422"),
}
# Propiedades que hoy no se administran: no se leen de la foto de Zafiro PM (aunque el portal las muestre).
PROPIEDADES_NO_ADMINISTRADAS = {"farmstay"}  # Heavenly Highlands
ORIGENES_ZAFIRO = {"Airbnb", "Directa", "Dueño", "Booking", "VRBO"}
MAX_FILAS_FOTO = 3000


def normalizar_foto(filas: list) -> dict:
    """Convierte las filas leídas del portal [casa, huésped, origen, entrada, salida, nota]
    (o diccionarios con esas claves) en reservas por unidad. Devuelve:
      reservas: lista de {property_id, unit_id, inicio, fin, tipo, origen, huesped, nota, uid}
      sin_equivalencia: {nombre de casa: cantidad}   descartadas: filas inválidas   duplicadas: repetidas
    Una reserva repetida (mismas fechas en la misma unidad, ej. Casa Levita y Casa Lévita + Studio)
    se guarda una sola vez; gana la confirmada sobre la consulta."""
    sin_equivalencia: dict[str, int] = {}
    descartadas = duplicadas = 0
    por_clave: dict[tuple, dict] = {}
    for fila in filas:
        if isinstance(fila, dict):
            fila = [fila.get(k, "") for k in ("casa", "huesped", "origen", "entrada", "salida", "nota")]
        if not isinstance(fila, (list, tuple)) or len(fila) < 5:
            descartadas += 1
            continue
        casa, huesped, origen, entrada, salida = (str(x or "").strip() for x in fila[:5])
        nota = str(fila[5] if len(fila) > 5 and fila[5] else "").strip()
        destino = EQUIVALENCIAS_ZAFIRO.get(casa)
        if destino and destino[0] in PROPIEDADES_NO_ADMINISTRADAS:
            continue
        if not destino:
            sin_equivalencia[casa] = sin_equivalencia.get(casa, 0) + 1
            continue
        try:
            ini, fin = date.fromisoformat(entrada), date.fromisoformat(salida)
        except ValueError:
            descartadas += 1
            continue
        if fin <= ini or origen not in ORIGENES_ZAFIRO:
            descartadas += 1
            continue
        tipo = "consulta" if "consulta" in nota.lower() else "reserva"
        reserva = {
            "property_id": destino[0], "unit_id": destino[1], "inicio": entrada, "fin": salida, "tipo": tipo,
            "origen": origen, "huesped": huesped[:80], "nota": nota[:120],
            "uid": f"zpm|{destino[1] or destino[0]}|{entrada}|{salida}",
        }
        clave = (destino[0], destino[1], entrada, salida)
        previa = por_clave.get(clave)
        if previa is None:
            por_clave[clave] = reserva
        else:
            duplicadas += 1
            if previa["tipo"] == "consulta" and tipo == "reserva":
                por_clave[clave] = reserva
    return {
        "reservas": sorted(por_clave.values(), key=lambda r: (r["property_id"], r["unit_id"], r["inicio"])),
        "sin_equivalencia": sin_equivalencia, "descartadas": descartadas, "duplicadas": duplicadas,
    }


def fusionar_foto(filas: list[dict], foto: dict | None) -> list[dict]:
    """Combina los calendarios iCal con la foto de Zafiro PM:
      - Unidades con iCal: el iCal manda (fechas al día); si una reserva tiene las mismas fechas
        que una de la foto, se le agrega el nombre del huésped y el origen real.
      - Unidades sin iCal: se dibujan con la foto, marcadas fuente='zafiro'."""
    if not foto or not foto.get("reservas"):
        return filas
    por_unidad: dict[tuple[str, str], list[dict]] = {}
    for r in foto["reservas"]:
        if r["property_id"] in PROPIEDADES_NO_ADMINISTRADAS:  # por si la foto guardada es anterior a esta regla
            continue
        por_unidad.setdefault((r["property_id"], r.get("unit_id") or ""), []).append(r)
    resultado = []
    con_ical = set()
    for fila in filas:
        clave = _clave(fila)
        con_ical.add(clave)
        mismas = {(r["inicio"], r["fin"]): r for r in por_unidad.get(clave, [])}
        eventos = []
        for ev in fila.get("eventos") or []:
            r = mismas.get((ev.get("inicio"), ev.get("fin")))
            if r and ev.get("tipo") in ("reserva", "bloqueo"):
                ev = {**ev, "huesped": r["huesped"], "nota": r["nota"], "origen": r["origen"]}
            eventos.append(ev)
        resultado.append({**fila, "eventos": eventos})
    for clave, reservas in por_unidad.items():
        if clave in con_ical:
            continue
        resultado.append({
            "property_id": clave[0], "unit_id": clave[1], "origen": "Airbnb", "fuente": "zafiro",
            "eventos": reservas, "ultima_lectura": foto.get("capturado_en"), "ultimo_error": None,
        })
    return resultado


# ------------------------------------------------------------
# Armado del multicalendario
# ------------------------------------------------------------

def _restar_reservas(bloqueo: dict, reservas: list[dict]) -> list[dict]:
    """Quita de un bloqueo los días ya cubiertos por reservas. Dos anuncios de la misma casa
    (por ejemplo, 6 y 8 personas) se bloquean entre sí: la reserva de uno aparece como
    'Not available' en el otro. Devuelve 0, 1 o más tramos del bloqueo que quedan libres."""
    tramos = [(bloqueo["inicio"], bloqueo["fin"])]
    for r in sorted(reservas, key=lambda x: x["inicio"]):
        siguiente = []
        for ini, fin in tramos:
            if r["fin"] <= ini or r["inicio"] >= fin:
                siguiente.append((ini, fin))
                continue
            if ini < r["inicio"]:
                siguiente.append((ini, r["inicio"]))
            if r["fin"] < fin:
                siguiente.append((r["fin"], fin))
        tramos = siguiente
    return [{**bloqueo, "inicio": ini, "fin": fin} for ini, fin in tramos]


def _clave(fila: dict) -> tuple[str, str]:
    return (fila["property_id"], fila.get("unit_id") or "")


def armar_multicalendario(filas: list[dict], nombres: dict[tuple[str, str], str], desde: date, dias: int) -> dict:
    """Une los calendarios de cada unidad (clave: property_id + unit_id), recorta a la ventana [desde, desde+dias) y marca
    los días de cambio de huésped. Una reserva que cubre un bloqueo idéntico se queda sola
    (Airbnb suele repetir la misma noche como 'Reserved' y como 'Not available')."""
    hasta = desde + timedelta(days=dias)
    por_casa: dict[tuple[str, str], list[dict]] = {}
    for fila in filas:
        for ev in fila.get("eventos") or []:
            try:
                ini = date.fromisoformat(ev["inicio"])
                fin = date.fromisoformat(ev["fin"])
            except (KeyError, ValueError):
                continue
            if fin <= desde or ini >= hasta:
                continue
            por_casa.setdefault(_clave(fila), []).append({
                "uid": ev.get("uid"), "inicio": ev["inicio"], "fin": ev["fin"],
                "tipo": ev.get("tipo", "reserva"), "origen": ev.get("origen") or fila.get("origen", "Airbnb"),
                "resumen": ev.get("resumen", ""), "reserva_url": ev.get("reserva_url"),
                "telefono_ult4": ev.get("telefono_ult4"), "huesped": ev.get("huesped"), "nota": ev.get("nota"),
            })
    estados: dict[tuple[str, str], dict] = {}
    for fila in filas:
        e = estados.setdefault(_clave(fila), {"ultima_lectura": None, "errores": 0, "calendarios": 0})
        e["calendarios"] += 1
        if fila.get("ultimo_error"):
            e["errores"] += 1
        lec = fila.get("ultima_lectura")
        if lec and (e["ultima_lectura"] is None or lec > e["ultima_lectura"]):
            e["ultima_lectura"] = lec
    casas = []
    for clave in sorted(estados, key=lambda k: (nombres.get(k) or k[1] or k[0]).lower()):
        pid, uid = clave
        evs = por_casa.get(clave, [])
        reservas = [e for e in evs if e["tipo"] == "reserva"]
        visibles = list(reservas) + [e for e in evs if e["tipo"] == "consulta"]
        for b in (e for e in evs if e["tipo"] == "bloqueo"):
            visibles.extend(_restar_reservas(b, reservas))
        visibles.sort(key=lambda e: (e["inicio"], e["fin"]))
        salidas = {r["fin"] for r in reservas}
        for r in reservas:
            r["cambio_mismo_dia"] = r["inicio"] in salidas
        casas.append({
            "property_id": pid, "unit_id": uid, "nombre": nombres.get(clave) or uid or pid, "eventos": visibles,
            "fuente": "zafiro" if all(f.get("fuente") == "zafiro" for f in filas if _clave(f) == clave) else "ical",
            **estados[clave],
        })
    return {"desde": desde.isoformat(), "dias": dias, "casas": casas}


async def _unidades_de(property_id: str) -> list[str] | None:
    """Ids de unidad de una propiedad (en el orden de la ficha). None si la propiedad no existe."""
    for fila in await supabase_client.listar_propiedades_con_datos():
        if fila["id"] == property_id:
            return [u.get("id") for u in (fila.get("datos") or {}).get("units", []) or [] if u.get("id")] or [""]
    return None


def nombres_de_unidades(propiedades: list[dict]) -> dict[tuple[str, str], str]:
    """{(property_id, unit_id): nombre para mostrar}. Con varias unidades se muestra el nombre
    de la unidad (ej. 'Praia 42'); con una sola, el de la propiedad."""
    nombres: dict[tuple[str, str], str] = {}
    for p in propiedades:
        unidades = [u for u in (p.get("datos") or {}).get("units", []) or [] if u.get("id")]
        if len(unidades) > 1:
            for u in unidades:
                nombres[(p["id"], u["id"])] = (u.get("name") or u.get("nombre") or u["id"]).strip()
        else:
            nombres[(p["id"], unidades[0]["id"] if unidades else "")] = p.get("nombre") or p["id"]
    return nombres


# ------------------------------------------------------------
# Endpoints
# ------------------------------------------------------------

def _verificar(x_admin_key: str | None) -> None:
    from app.admin import _verificar_admin_key  # import tardío: evita ciclos con admin
    _verificar_admin_key(x_admin_key)


def _verificar_lectura(x_admin_key: str | None) -> None:
    """Endpoints de consulta y de uso diario (ver calendario, entradas, marcar «hecho», actualizar lecturas).
    Acepta la clave de administrador o la «clave de uso» (ZAFIRO_CLAVE_USO), que NO sirve para editar nada:
    todo lo que cambia propiedades, calendarios o configuración sigue usando solo `_verificar`."""
    clave_uso = (os.getenv("ZAFIRO_CLAVE_USO") or "").strip()
    if clave_uso and x_admin_key and secrets.compare_digest(x_admin_key.encode(), clave_uso.encode()):
        return
    _verificar(x_admin_key)


def _publico(fila: dict) -> dict:
    """Fila sin el enlace completo."""
    return {
        "id": fila["id"], "property_id": fila["property_id"], "unit_id": fila.get("unit_id") or "", "origen": fila.get("origen"),
        "url_enmascarada": enmascarar_url(fila["url"]), "activo": fila.get("activo", True),
        "ultima_lectura": fila.get("ultima_lectura"), "ultimo_error": fila.get("ultimo_error"),
        "eventos": len(fila.get("eventos") or []),
    }


@router.get("/admin/calendarios")
async def listar(x_admin_key: str | None = Header(default=None)):
    _verificar_lectura(x_admin_key)
    filas = await supabase_client.listar_calendarios_ical()
    if filas is None:
        raise HTTPException(status_code=502, detail="No se pudieron leer los calendarios.")
    return {"calendarios": [_publico(f) for f in filas], "sincronizacion": dict(_estado)}


@router.post("/admin/calendarios")
async def agregar(payload: dict, x_admin_key: str | None = Header(default=None)):
    """Body: {property_id, url, origen?}. Guarda el enlace y lo lee de inmediato."""
    _verificar(x_admin_key)
    property_id = (payload.get("property_id") or "").strip()
    unit_id = (payload.get("unit_id") or "").strip()
    origen = (payload.get("origen") or "Airbnb").strip()
    if not property_id:
        raise HTTPException(status_code=400, detail="Falta 'property_id'.")
    if origen not in ORIGENES_VALIDOS:
        raise HTTPException(status_code=400, detail=f"'origen' debe ser uno de: {', '.join(sorted(ORIGENES_VALIDOS))}.")
    try:
        url = validar_url(payload.get("url") or "")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    unidades = await _unidades_de(property_id)
    if unidades is None:
        raise HTTPException(status_code=404, detail="Esa casa no existe.")
    if unit_id and unit_id not in unidades:
        raise HTTPException(status_code=400, detail="Esa unidad no pertenece a la casa.")
    if len(unidades) > 1 and not unit_id:
        raise HTTPException(status_code=400, detail="Esa casa tiene varias unidades: elegí cuál.")
    if len(unidades) == 1:
        unit_id = unidades[0]
    fila = await supabase_client.crear_calendario_ical(property_id, unit_id, url, origen)
    if not fila:
        raise HTTPException(status_code=500, detail="No se pudo guardar el calendario.")
    lectura = await sincronizar_calendario(fila)
    fila = next((f for f in (await supabase_client.listar_calendarios_ical() or []) if f["id"] == fila["id"]), fila)
    return {"calendario": _publico(fila), "lectura": lectura}


@router.delete("/admin/calendarios/{calendario_id}")
async def borrar(calendario_id: int, x_admin_key: str | None = Header(default=None)):
    _verificar(x_admin_key)
    filas = await supabase_client.listar_calendarios_ical() or []
    if calendario_id not in {f["id"] for f in filas}:
        raise HTTPException(status_code=404, detail="Calendario no encontrado.")
    if not await supabase_client.borrar_calendario_ical(calendario_id):
        raise HTTPException(status_code=500, detail="No se pudo borrar el calendario.")
    return {"ok": True}


@router.post("/admin/calendarios/sincronizar")
async def sincronizar(x_admin_key: str | None = Header(default=None)):
    """Botón 'Actualizar ahora': lee todos los calendarios en segundo plano."""
    _verificar_lectura(x_admin_key)
    if _estado["corriendo"]:
        raise HTTPException(status_code=409, detail="Ya hay una lectura en curso.")
    asyncio.get_running_loop().create_task(sincronizar_todos())
    return {**_estado, "corriendo": True}


@router.get("/admin/calendarios/estado")
async def estado(x_admin_key: str | None = Header(default=None)):
    _verificar_lectura(x_admin_key)
    return dict(_estado)


@router.get("/admin/multicalendario")
async def multicalendario(
    desde: str | None = Query(None, description="YYYY-MM-DD; por defecto, 3 días atrás"),
    dias: int = Query(60, ge=7, le=180),
    x_admin_key: str | None = Header(default=None),
):
    _verificar_lectura(x_admin_key)
    try:
        inicio = date.fromisoformat(desde) if desde else date.today() - timedelta(days=3)
    except ValueError:
        raise HTTPException(status_code=400, detail="'desde' debe ser YYYY-MM-DD.")
    filas = await supabase_client.listar_calendarios_ical(solo_activos=True)
    if filas is None:
        raise HTTPException(status_code=502, detail="No se pudieron leer los calendarios.")
    props = await supabase_client.listar_propiedades_con_datos()
    foto = await supabase_client.obtener_foto_calendario()
    resultado = armar_multicalendario(fusionar_foto(filas, foto), nombres_de_unidades(props), inicio, dias)
    resultado["foto_de"] = (foto or {}).get("capturado_en")
    return resultado


@router.post("/admin/multicalendario/foto")
async def cargar_foto(payload: dict, x_admin_key: str | None = Header(default=None)):
    """Carga la foto de reservas leída del portal de Zafiro PM. Reemplaza la anterior.
    Body: {capturado_en?, reservas: [[casa, huesped, origen, entrada, salida, nota], ...]}."""
    _verificar(x_admin_key)
    filas = payload.get("reservas")
    if not isinstance(filas, list) or not filas:
        raise HTTPException(status_code=400, detail="Falta 'reservas' (una lista con al menos una fila).")
    if len(filas) > MAX_FILAS_FOTO:
        raise HTTPException(status_code=400, detail=f"Demasiadas filas (máximo {MAX_FILAS_FOTO}).")
    r = normalizar_foto(filas)
    if not r["reservas"]:
        raise HTTPException(status_code=400, detail={"mensaje": "Ninguna fila coincide con una casa del panel.", "errores": [f"{k} ({v})" for k, v in r["sin_equivalencia"].items()][:5]})
    capturado = (payload.get("capturado_en") or datetime.now(timezone.utc).isoformat())[:40]
    if not await supabase_client.guardar_foto_calendario(capturado, r["reservas"]):
        raise HTTPException(status_code=500, detail="No se pudo guardar la foto.")
    return {"guardadas": len(r["reservas"]), "sin_equivalencia": r["sin_equivalencia"],
            "descartadas": r["descartadas"], "duplicadas": r["duplicadas"], "capturado_en": capturado}


# ------------------------------------------------------------
# Entradas del día marcadas como atendidas (compartidas entre navegadores)
# ------------------------------------------------------------
_RE_CLAVE_ENTRADA = re.compile(r"^\d{4}-\d{2}-\d{2}\|[A-Za-z0-9_-]{1,80}\|[A-Za-z0-9_-]{0,80}\|\d{4}-\d{2}-\d{2}$")


def _validar_clave_entrada(clave: object) -> str:
    """La clave es "<día>|<property_id>|<unit_id>|<fin>"; se valida el formato y que las fechas existan."""
    if not isinstance(clave, str) or not _RE_CLAVE_ENTRADA.match(clave):
        raise HTTPException(status_code=400, detail="Clave de entrada inválida.")
    dia, _, _, fin = clave.split("|")
    try:
        d, f = date.fromisoformat(dia), date.fromisoformat(fin)
    except ValueError:
        raise HTTPException(status_code=400, detail="Clave de entrada inválida (fecha).")
    if f <= d:
        raise HTTPException(status_code=400, detail="Clave de entrada inválida (la salida debe ser posterior a la entrada).")
    return dia


# Avisos en vivo: cada navegador abierto mantiene una conexión (Server-Sent Events) y recibe un mensaje
# solo cuando alguien marca o desmarca una entrada. Es en memoria: sirve con una sola instancia del servidor
# (si hubiera varias, el navegador igual se corrige al reconectar, porque vuelve a leer la lista completa).
MAX_SUSCRIPTORES = 30
PING_SEGUNDOS = 20.0  # mensaje vacío para que el proxy no cierre la conexión por inactividad
_suscriptores: set[asyncio.Queue] = set()


def _difundir(evento: dict) -> None:
    for cola in list(_suscriptores):
        try:
            cola.put_nowait(evento)
        except asyncio.QueueFull:
            _suscriptores.discard(cola)  # cliente atascado: se desconecta y al reconectar relee la lista


async def _flujo_eventos(espera: float = PING_SEGUNDOS):
    cola: asyncio.Queue = asyncio.Queue(maxsize=100)
    _suscriptores.add(cola)  # primero se suscribe y recién después avisa "conectado": así no se pierde ningún cambio
    try:
        yield "retry: 3000\n\n"
        while True:
            try:
                evento = await asyncio.wait_for(cola.get(), timeout=espera)
                yield f"data: {json.dumps(evento)}\n\n"
            except asyncio.TimeoutError:
                yield ": ping\n\n"
    finally:
        _suscriptores.discard(cola)


@router.get("/admin/entradas-hechas/eventos")
async def eventos_entradas(x_admin_key: str | None = Header(default=None)):
    """Flujo de eventos en vivo: {clave, hecha} cada vez que alguien marca o desmarca una entrada."""
    _verificar_lectura(x_admin_key)
    if len(_suscriptores) >= MAX_SUSCRIPTORES:
        raise HTTPException(status_code=503, detail="Demasiadas conexiones abiertas.")
    return StreamingResponse(
        _flujo_eventos(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


@router.get("/admin/entradas-hechas")
async def listar_entradas_hechas(desde: str = Query(..., description="YYYY-MM-DD"), x_admin_key: str | None = Header(default=None)):
    _verificar_lectura(x_admin_key)
    try:
        date.fromisoformat(desde)
    except ValueError:
        raise HTTPException(status_code=400, detail="'desde' debe ser YYYY-MM-DD.")
    claves = await supabase_client.listar_entradas_hechas(desde)
    if claves is None:
        raise HTTPException(status_code=502, detail="No se pudieron leer las marcas (¿falta crear la tabla entradas_hechas en Supabase?).")
    return {"hechas": claves}


@router.post("/admin/entradas-hechas")
async def marcar_entrada(payload: dict, x_admin_key: str | None = Header(default=None)):
    """Body: {clave, hecha: true|false}. Marca o desmarca una entrada del día."""
    _verificar_lectura(x_admin_key)
    clave = payload.get("clave")
    dia = _validar_clave_entrada(clave)
    hecha = payload.get("hecha")
    if not isinstance(hecha, bool):
        raise HTTPException(status_code=400, detail="Falta 'hecha' (true o false).")
    if not await supabase_client.marcar_entrada_hecha(clave, dia, hecha):
        raise HTTPException(status_code=502, detail="No se pudo guardar la marca.")
    _difundir({"clave": clave, "hecha": hecha})
    if hecha:  # limpieza barata: solo al marcar, para que la tabla no crezca
        await supabase_client.borrar_entradas_hechas_antes((_hoy() - timedelta(days=DIAS_CONSERVAR)).isoformat())
    return {"clave": clave, "hecha": hecha}

"""
Lectura de las dos fuentes externas que se comparan contra la Información
Sofía en la pestaña "Revisión de anuncios" del panel:

  - Anuncio de Airbnb (airbnb.co.cr/rooms/<id>)
  - Guía Huésped Zafiro (auditoria.zafiropm.com/g/<uuid>)

Cada fuente se lee solo cuando alguien toca su botón. El resultado queda en
configuracion_general (clave "referenciaExterna") y el panel lo compara en
vivo contra los datos de las propiedades. Si una fuente bloquea o falla para
una unidad, se conserva la lectura anterior de esa unidad.
"""
import asyncio
import json
import logging
import re
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from app import supabase_client

logger = logging.getLogger("revision_externa")
router = APIRouter()

CLAVE = "referenciaExterna"
DOMINIO_GUIA = "https://auditoria.zafiropm.com"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "es-CR,es;q=0.9,en;q=0.8",
}


# ---------------------------------------------------------------- Guía ----

def _lineas_guia(html: str) -> list[str]:
    """La guía es una página de Next.js: el contenido viaja como filas JSON
    dentro de self.__next_f.push([1,"..."]). Se reconstruye el flujo, se
    recorre cada fila y se devuelven las líneas de texto en orden (los textos
    hermanos de un mismo elemento se unen en una sola línea)."""
    trozos = re.findall(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)', html)
    flujo = "".join(json.loads(t) for t in trozos)
    salida: list[str] = []

    def hijos(c):
        if isinstance(c, str):
            salida.append(c)
            return
        if not isinstance(c, list):
            if c:
                nodo(c)
            return
        if c and c[0] == "$" and len(c) > 1 and isinstance(c[1], str):
            nodo(c)
            return
        buf = ""
        for x in c:
            if isinstance(x, str):
                buf += x
            else:
                if buf:
                    salida.append(buf)
                    buf = ""
                nodo(x)
        if buf:
            salida.append(buf)

    def nodo(n):
        if isinstance(n, str):
            salida.append(n)
        elif isinstance(n, list):
            if len(n) > 1 and n[0] == "$" and isinstance(n[1], str):
                props = n[3] if len(n) > 3 and isinstance(n[3], dict) else {}
                if "children" in props:
                    hijos(props["children"])
            else:
                for x in n:
                    nodo(x)
        elif isinstance(n, dict):
            for v in n.values():
                nodo(v)

    for fila in flujo.split("\n"):
        m = re.match(r"^[0-9a-f]+:(.*)$", fila, re.S)
        if not m:
            continue
        try:
            nodo(json.loads(m.group(1)))
        except ValueError:
            continue
    return [s.strip() for s in salida if s and s.strip()]


def _hora_24(texto: str | None) -> int | None:
    m = re.search(r"(\d{1,2})(?:\s*:\s*\d\d)?\s*(a\.?\s?m|p\.?\s?m)", (texto or "").lower())
    if not m:
        return None
    h = int(m.group(1))
    pm = m.group(2).startswith("p")
    if pm and h < 12:
        h += 12
    if not pm and h == 12:
        h = 0
    return h


def parsear_guia(html: str) -> dict:
    L = _lineas_guia(html)
    if not L:
        raise ValueError("La página no trajo contenido de guía.")

    def despues(etiqueta):
        for i, s in enumerate(L):
            if s == etiqueta and i + 1 < len(L):
                return L[i + 1]
        return None

    codigo = None
    if "Access codes" in L:
        i = L.index("Access codes")
        bloque = L[i + 1:i + 7]
        if len(bloque) >= 2 and not re.search(r"for your security", bloque[0], re.I):
            codigo = bloque[1]

    ci = next((s for s in L if s.startswith("Check-in ·")), None)
    co = next((s for s in L if s.startswith("Check-out ·")), None)
    todo = "\n".join(L)
    coords = re.search(r"coordinates:\s*(-?\d+\.\d+)\s*,\s*(-?\d+\.\d+)", todo)

    mascotas = None
    if "House rules" in L:
        i = L.index("House rules")
        fin = next((j for j in range(i + 1, len(L)) if L[j] in ("Pet rules", "Local recommendations") or L[j].startswith("Emergencies")), len(L))
        reglas = "\n".join(L[i + 1:fin]).lower()
        if re.search(r"no pets|pets are not allowed|pets not allowed|no se permiten mascotas", reglas):
            mascotas = False
        elif re.search(r"pets? (are )?allowed|pets welcome|allow pets", reglas):
            mascotas = True

    return {
        "red": despues("Network"),
        "clave": despues("Password"),
        "codigo": codigo,
        "coords": f"{coords.group(1)},{coords.group(2)}" if coords else None,
        "mascotas": mascotas,
        "checkin": _hora_24(ci),
        "checkout": _hora_24(co),
    }


# -------------------------------------------------------------- Airbnb ----

def parsear_airbnb(html: str, room_id: str) -> dict:
    m = re.search(r'<script[^>]*id="data-deferred-state-0"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        raise ValueError("La página de Airbnb no trajo los datos (posible bloqueo).")
    estado = json.loads(m.group(1))

    cap = None
    textos: list[str] = []

    def recorrer(o):
        nonlocal cap
        if isinstance(o, dict):
            if cap is None and isinstance(o.get("personCapacity"), int):
                cap = o["personCapacity"]
            for v in o.values():
                recorrer(v)
        elif isinstance(o, list):
            for v in o:
                recorrer(v)
        elif isinstance(o, str):
            textos.append(o)

    recorrer(estado)

    def numero(patron, fuente):
        mm = re.search(patron, fuente)
        return float(mm.group(1).replace(",", ".")) if mm else None

    ov = next((s for s in textos if ("★" in s or re.match(r"^(Alojamiento|Casa|Apartamento|Vivienda)", s)) and re.search(r"habitaci|cama", s)), "")
    habitaciones = numero(r"(\d+(?:,\d)?) habitaci", ov)
    camas = numero(r"(\d+(?:,\d)?) camas?", ov)
    banos = numero(r"(\d+(?:,\d)?) baños?", ov)

    mm = re.search(r"Check-out antes de las (\d{1,2}:\d\d\s*[ap]\.?\s?m)", html, re.I) or re.search(r"check-out (?:es )?a las (\d{1,2}:\d\d\s*[ap]\.?\s?m)", html, re.I)
    checkout = _hora_24(mm.group(1)) if mm else None

    mascotas = None
    if any(re.match(r"^No se admiten mascotas|^No se permiten mascotas", s) for s in textos):
        mascotas = False
    elif any(re.match(r"^Se admiten mascotas|^Se permiten mascotas", s) for s in textos):
        mascotas = True

    fotos = {u.split("?")[0] for u in re.findall(r'https://a0\.muscache\.com/im/pictures/[^"\\ ]*Hosting-%s[^"\\ ]*' % re.escape(room_id), html)}
    if cap is None:
        raise ValueError("No se encontró la capacidad en el anuncio.")
    entero = lambda v: None if v is None else (int(v) if v == int(v) else v)
    return {
        "capacidad": cap, "habitaciones": entero(habitaciones), "camas": entero(camas), "banos": entero(banos),
        "mascotas": mascotas, "checkout": checkout, "fotos": len(fotos),
    }


# ------------------------------------------------------------- Lectura ----

async def _leer(cliente: httpx.AsyncClient, url: str) -> str:
    resp = await cliente.get(url, headers=HEADERS)
    if resp.status_code != 200:
        raise ValueError(f"HTTP {resp.status_code}")
    return resp.text


def _objetivos(propiedades: list[dict], fuente: str) -> dict[str, str]:
    """{unit_id: url} de lo que hay que leer, sacado de las propiedades actuales."""
    res: dict[str, str] = {}
    for f in propiedades:
        datos = f.get("datos") or {}
        for u in datos.get("units") or []:
            uid = u.get("id")
            if not uid:
                continue
            if fuente == "airbnb":
                m = re.search(r"/rooms/(\d+)", str((u.get("listing") or {}).get("airbnbUrl") or ""))
                if m:
                    res[uid] = m.group(1)
            else:
                url = str((u.get("guiaDigital") or {}).get("url") or (datos.get("guiaDigital") or {}).get("url") or "")
                m = re.search(r"/g/([0-9a-fA-F-]{36})", url)
                if m:
                    res[uid] = m.group(1)
    return res


async def actualizar_fuente(fuente: str) -> dict:
    propiedades = await supabase_client.listar_propiedades_con_datos()
    objetivos = _objetivos(propiedades, fuente)
    referencia = await supabase_client.obtener_configuracion_general(CLAVE, default=None) or {"unidades": {}, "fechas": {}}
    referencia.setdefault("unidades", {})
    referencia.setdefault("fechas", {})
    clave_fuente = "airbnb" if fuente == "airbnb" else "guia"
    sem = asyncio.Semaphore(3)
    errores: list[str] = []
    leidos = 0

    async with httpx.AsyncClient(timeout=25.0, follow_redirects=True) as cliente:
        async def uno(uid: str, ident: str):
            nonlocal leidos
            async with sem:
                try:
                    if fuente == "airbnb":
                        html = await _leer(cliente, f"https://www.airbnb.co.cr/rooms/{ident}")
                        dato = parsear_airbnb(html, ident)
                    else:
                        html = await _leer(cliente, f"{DOMINIO_GUIA}/g/{ident}")
                        dato = parsear_guia(html)
                except Exception as e:  # una unidad que falla no tumba a las demás
                    errores.append(f"{uid}: {e}")
                    return
                previo = referencia["unidades"].setdefault(uid, {}).get(clave_fuente) or {}
                nuevo = {**previo, **{k: v for k, v in dato.items() if v is not None}}
                if "fotos" in previo and "fotos" in dato:
                    nuevo["fotos"] = max(previo["fotos"], dato["fotos"])
                referencia["unidades"][uid][clave_fuente] = nuevo
                leidos += 1
                await asyncio.sleep(0.4)

        await asyncio.gather(*(uno(uid, ident) for uid, ident in objetivos.items()))

    if leidos:
        referencia["fechas"][clave_fuente] = datetime.now(timezone.utc).isoformat()
        if not await supabase_client.upsert_configuracion_general(CLAVE, referencia):
            raise RuntimeError("No se pudo guardar la lectura en Supabase.")
    return {"fuente": fuente, "leidos": leidos, "total": len(objetivos), "errores": errores, "referencia": referencia}


# ----------------------------------------------------------- Endpoints ----

@router.get("/admin/revision/referencia")
async def obtener_referencia(x_admin_key: str | None = Header(default=None)):
    from app.admin import _verificar_admin_key
    _verificar_admin_key(x_admin_key)
    return await supabase_client.obtener_configuracion_general(CLAVE, default=None) or {}


@router.post("/admin/revision/actualizar/{fuente}")
async def actualizar(fuente: str, x_admin_key: str | None = Header(default=None)):
    from app.admin import _verificar_admin_key
    _verificar_admin_key(x_admin_key)
    if fuente not in ("airbnb", "guia"):
        raise HTTPException(status_code=400, detail="La fuente debe ser 'airbnb' o 'guia'.")
    try:
        return await actualizar_fuente(fuente)
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))


def parsear_anuncio_completo(html: str, room_id: str) -> dict:
    """Lo que parsear_airbnb() lee, más el título y las URLs de las fotos,
    para precargar la ficha de una unidad desde su anuncio."""
    dato = parsear_airbnb(html, room_id)
    t = re.search(r"<title[^>]*>(.*?)</title>", html, re.S)
    titulo = None
    if t:
        import html as _h
        titulo = _h.unescape(t.group(1)).split(" - ")[0].strip() or None
    fotos = []
    for u in re.findall(r'https://a0\.muscache\.com/im/pictures/[^"\\ ]*Hosting-%s[^"\\ ]*' % re.escape(room_id), html):
        base = u.split("?")[0]
        if base not in fotos:
            fotos.append(base)
    # Todas las fotos del anuncio, en el orden de la página, a 1200 px de ancho
    # (la versión "original" pesa varios MB cada una).
    return {**dato, "titulo": titulo, "fotos_urls": [f + "?im_w=1200" for f in fotos]}


class LeerAnuncio(BaseModel):
    url: str


@router.post("/admin/revision/leer-anuncio")
async def leer_anuncio(body: LeerAnuncio, x_admin_key: str | None = Header(default=None)):
    from app.admin import _verificar_admin_key
    _verificar_admin_key(x_admin_key)
    m = re.match(r"^https?://([a-z0-9-]+\.)?airbnb\.[a-z.]+/rooms/(\d{6,25})", body.url.strip(), re.I)
    if not m:
        raise HTTPException(status_code=400, detail="El link debe ser de un anuncio de Airbnb (…/rooms/<número>).")
    room_id = m.group(2)
    try:
        async with httpx.AsyncClient(timeout=25.0, follow_redirects=True) as cliente:
            html = await _leer(cliente, f"https://www.airbnb.co.cr/rooms/{room_id}")
        return parsear_anuncio_completo(html, room_id)
    except ValueError as e:
        raise HTTPException(status_code=502, detail=f"No se pudo leer el anuncio: {e}")
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"No se pudo conectar con Airbnb: {e}")

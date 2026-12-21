"""
Completar datos vacíos desde el anuncio de Airbnb.

Lee del anuncio (el JSON `data-deferred-state-0` de la página pública) lo
que la app no tiene cargado todavía y lo agrega SOLO si el campo está vacío:

  - Reglas de la casa (estándar + adicionales del anfitrión) y los datos de
    seguridad del anuncio (cámaras, alarma de monóxido, detector de humo)
    -> publicInfo.rules (un bloque de texto).
  - "Cómo desplazarse" del anuncio -> requisitosCheckIn.detalle.

Nunca pisa un dato existente. Por defecto solo muestra qué agregaría
(aplicar=False); con aplicar=True guarda y reindexa.
"""
import asyncio
import copy
import html as _html
import json
import logging
import re
import unicodedata

import httpx

from app import supabase_client, property_service
from app.completitud import _util
from app.revision_externa import HEADERS, _leer

logger = logging.getLogger("airbnb_vacios")

ETIQUETA_REGLAS = "Reglas de la casa (según el anuncio de Airbnb)"


def _limpio(texto) -> str:
    if not isinstance(texto, str):
        return ""
    t = re.sub(r"<br\s*/?>", "\n", texto, flags=re.I)
    t = re.sub(r"<[^>]+>", "", t)
    return _html.unescape(t).strip()


def _sin_tildes(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s.lower()) if unicodedata.category(c) != "Mn")


def _texto_item(nodo) -> str:
    c = (nodo or {}).get("content") or {}
    return _limpio(c.get("localizedString") or c.get("localizedStringWithTranslationPreference") or "")


def _presentacion(html: str) -> dict:
    m = re.search(r'<script[^>]*id="data-deferred-state-0"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        raise ValueError("La página de Airbnb no trajo los datos (posible bloqueo).")
    estado = json.loads(m.group(1))
    hallado: dict = {}

    def buscar(o):
        if hallado:
            return
        if isinstance(o, dict):
            pdp = o.get("pdpPresentation")
            if isinstance(pdp, dict) and isinstance(pdp.get("rules"), dict):
                hallado.update(pdp)
                return
            for v in o.values():
                buscar(v)
        elif isinstance(o, list):
            for v in o:
                buscar(v)

    buscar(estado)
    if not hallado:
        raise ValueError("No se encontró la sección de reglas en el anuncio.")
    return hallado


def extraer_politicas(html: str) -> dict:
    """{'reglas_estandar': [str], 'reglas_anfitrion': [str], 'seguridad': [str], 'como_llegar': str|None}"""
    pdp = _presentacion(html)

    estandar: list[str] = []
    anfitrion: list[str] = []
    for grupo in (pdp.get("rules") or {}).get("groupItems") or []:
        for item in grupo.get("items") or []:
            titulo = _limpio(item.get("title"))
            desc = _texto_item(item.get("description"))
            if str(item.get("id", "")).startswith("HOUSE_RULES_ADDITIONAL"):
                anfitrion.extend(l.strip() for l in desc.split("\n") if l.strip())
            elif titulo:
                estandar.append(titulo + (f": {desc}" if desc else ""))

    seguridad: list[str] = []
    for grupo in (pdp.get("safetyAndProperty") or {}).get("groupItems") or []:
        for item in grupo.get("items") or []:
            titulo = _limpio(item.get("title"))
            desc = _texto_item(item.get("description"))
            if titulo:
                seguridad.append(titulo + (f": {desc}" if desc else ""))

    como_llegar = None
    for d in ((pdp.get("location") or {}).get("seeAllLocationDetails") or []):
        if d.get("id") == "transit":
            como_llegar = _texto_item(d.get("content")) or None

    return {"reglas_estandar": estandar, "reglas_anfitrion": anfitrion, "seguridad": seguridad, "como_llegar": como_llegar}


_CATEGORIAS = {
    "mascotas": re.compile(r"mascota|animal"),
    "fumar": re.compile(r"fumar|vape|cigarr"),
    "fiestas": re.compile(r"fiesta|evento"),
    "capacidad": re.compile(r"(huesped|persona).*\d|\d.*(huesped|persona)"),
}


def _categorias(linea: str) -> set[str]:
    n = _sin_tildes(linea)
    return {c for c, rx in _CATEGORIAS.items() if rx.search(n)}


def armar_bloque_reglas(pol: dict) -> str | None:
    """Texto de reglas + seguridad, sin repetir las reglas del anfitrión que
    ya dicen lo mismo que las estándar (huéspedes, mascotas, fumar, fiestas)."""
    estandar = pol.get("reglas_estandar") or []
    cubiertas: set[str] = set()
    for l in estandar:
        cubiertas |= _categorias(l)
    extra = []
    for l in pol.get("reglas_anfitrion") or []:
        cats = _categorias(l)
        if cats and cats <= cubiertas:
            continue
        extra.append(l)
    reglas = estandar + extra
    seguridad = pol.get("seguridad") or []
    if not reglas and not seguridad:
        return None
    partes = []
    if reglas:
        partes.append(ETIQUETA_REGLAS + "\n" + "\n".join(f"· {l}" for l in reglas))
    if seguridad:
        partes.append("Seguridad (según el anuncio de Airbnb)\n" + "\n".join(f"· {l}" for l in seguridad))
    return "\n\n".join(partes)


def faltantes(prop: dict) -> dict:
    """Qué campos están vacíos en la app y Airbnb podría completar."""
    sin_reglas = not (_util("; ".join(prop.get("rules") or [])) or _util("; ".join((prop.get("publicInfo") or {}).get("rules") or [])))
    sin_llegar = not (_util((prop.get("guiaDigital") or {}).get("comoLlegar")) or _util((prop.get("requisitosCheckIn") or {}).get("detalle")))
    return {"reglas": sin_reglas, "como_llegar": sin_llegar}


def aplicar_vacios(prop: dict, pol: dict) -> tuple[dict, list[str]]:
    """Copia de `prop` con lo que Airbnb aporta SOLO en los campos vacíos.
    Devuelve (copia, [campos aplicados])."""
    nueva = copy.deepcopy(prop)
    falta = faltantes(prop)
    aplicados: list[str] = []
    if falta["reglas"]:
        bloque = armar_bloque_reglas(pol)
        if bloque:
            pub = dict(nueva.get("publicInfo") or {})
            pub["rules"] = [bloque]
            nueva["publicInfo"] = pub
            aplicados.append("reglas")
    if falta["como_llegar"] and pol.get("como_llegar"):
        req = dict(nueva.get("requisitosCheckIn") or {})
        req["detalle"] = pol["como_llegar"]
        req.setdefault("resumen", "")
        req.setdefault("link", "")
        req.setdefault("linkLabel", "")
        nueva["requisitosCheckIn"] = req
        aplicados.append("como_llegar")
    return nueva, aplicados


def _ids_anuncio(prop: dict) -> list[str]:
    ids = []
    for u in prop.get("units") or []:
        m = re.search(r"/rooms/(\d+)", str((u.get("listing") or {}).get("airbnbUrl") or ""))
        if m and m.group(1) not in ids:
            ids.append(m.group(1))
    return ids


async def completar_vacios(aplicar: bool) -> dict:
    filas = await supabase_client.listar_propiedades_con_datos()
    informe: list[dict] = []
    guardadas = 0
    async with httpx.AsyncClient(timeout=25.0, follow_redirects=True) as cliente:
        for f in filas:
            prop = f.get("datos") or {}
            pid = prop.get("id") or f.get("id")
            nombre = prop.get("name") or f.get("nombre") or pid
            falta = faltantes(prop)
            if not any(falta.values()):
                continue
            fila = {"id": pid, "nombre": nombre, "faltan": [k for k, v in falta.items() if v], "agregaria": [], "error": None}
            ids = _ids_anuncio(prop)
            if not ids:
                fila["error"] = "Ninguna unidad tiene link de Airbnb."
                informe.append(fila)
                continue
            pol = None
            for rid in ids:
                try:
                    pol = extraer_politicas(await _leer(cliente, f"https://www.airbnb.co.cr/rooms/{rid}"))
                    break
                except Exception as e:  # sigue con el próximo anuncio de la propiedad
                    fila["error"] = f"{rid}: {e}"
                await asyncio.sleep(0.4)
            if pol is None:
                informe.append(fila)
                continue
            fila["error"] = None
            nueva, aplicados = aplicar_vacios(prop, pol)
            fila["agregaria"] = aplicados
            if aplicar and aplicados:
                try:
                    await property_service.guardar_y_reindexar_property(nueva)
                    guardadas += 1
                    fila["guardado"] = True
                except Exception as e:
                    logger.error(f"No se pudo guardar {pid}: {e}")
                    fila["error"] = f"No se pudo guardar: {e}"
            informe.append(fila)
            await asyncio.sleep(0.4)
    return {"aplicado": aplicar, "guardadas": guardadas, "propiedades": informe}

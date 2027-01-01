"""
Cliente de Supabase (REST + RPC) usando httpx async.

Diseño: `properties.datos` guarda el JSON completo y verbatim de cada
propiedad (fuente de verdad para el sitio); `knowledge_chunks` es un
índice derivado, solo para que el bot busque por significado.
"""
import asyncio
import httpx
import logging
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from app.config import settings

logger = logging.getLogger("supabase_client")


def _iso_url(dt) -> str:
    """ISO 8601 con sufijo 'Z' en vez de '+00:00' — para usar en query
    strings de URL. El '+' se corrompe ahí (PostgREST/el server lo
    interpreta como espacio), 'Z' es equivalente para UTC y no tiene
    ese problema. Nunca usar para el cuerpo JSON de un POST/PATCH —
    ahí el '+' normal no tiene ningún problema."""
    return dt.isoformat().replace("+00:00", "Z")


def _headers() -> dict:
    return {
        "apikey": settings.SUPABASE_KEY,
        "Authorization": f"Bearer {settings.SUPABASE_KEY}",
        "Content-Type": "application/json",
    }


def _base_url() -> str:
    return settings.SUPABASE_URL.rstrip("/")


async def buscar_contexto_semantico(
    pregunta: str,
    embedding: list[float],
    match_count: int = 5,
    audiencia: str = "admin",
    property_id: str | None = None,
) -> list[dict]:
    """Llama a busqueda_hibrida_propiedades (texto + vector combinados
    con RRF) — corre en milisegundos gracias a los índices gin/ivfflat,
    sin escanear toda la tabla."""
    url = f"{_base_url()}/rest/v1/rpc/busqueda_hibrida_propiedades"
    payload = {
        "query_text": pregunta,
        "query_embedding": embedding,
        "match_count": match_count,
        "rrf_k": 60,
        "p_audiencia": audiencia,
        "p_property_id": property_id,
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(url, json=payload, headers=_headers())
        if resp.status_code == 200:
            return resp.json()
        logger.error(f"Error en busqueda_hibrida_propiedades: HTTP {resp.status_code}: {resp.text}")
        return []


# ------------------------------------------------------------
# Ingesta — usado por scripts/ingest_propiedades.py
# ------------------------------------------------------------

async def upsert_property(property_id: str, nombre: str, grupo: str | None, zona: str | None,
                           propietario: str | None, datos: dict) -> bool:
    """Upsert por id (mismo slug que ya usa el JSON) — reingestar el
    mismo archivo nunca duplica filas."""
    url = f"{_base_url()}/rest/v1/properties"
    payload = {
        "id": property_id, "nombre": nombre, "grupo": grupo, "zona": zona,
        "propietario": propietario, "datos": datos,
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(
            url, json=payload,
            headers={**_headers(), "Prefer": "resolution=merge-duplicates,return=minimal"}
        )
        if resp.status_code in (200, 201, 204):
            return True
        logger.error(f"Error en upsert_property({property_id}): HTTP {resp.status_code}: {resp.text}")
        return False


async def guardar_version_property(property_id: str, datos: dict, origen: str = "admin") -> bool:
    """Foto de la propiedad tal como quedó al guardar (tabla propiedades_versiones).
    Es un respaldo: si falla (p. ej. la tabla todavía no existe) solo se loguea y
    el guardado de la propiedad sigue valiendo igual."""
    url = f"{_base_url()}/rest/v1/propiedades_versiones"
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                url, json={"property_id": property_id, "datos": datos, "origen": origen},
                headers={**_headers(), "Prefer": "return=minimal"},
            )
        if resp.status_code in (200, 201, 204):
            return True
        logger.warning(f"No se guardó la versión de {property_id}: HTTP {resp.status_code}: {resp.text[:200]}")
    except Exception as e:
        logger.warning(f"No se guardó la versión de {property_id}: {e}")
    return False


async def obtener_configuracion_general(clave: str, default=None):
    url = f"{_base_url()}/rest/v1/configuracion_general?clave=eq.{clave}&select=valor"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, headers=_headers())
        if resp.status_code == 200 and resp.json():
            return resp.json()[0]["valor"]
        if resp.status_code != 200:
            logger.error(f"Error en obtener_configuracion_general({clave}): HTTP {resp.status_code}: {resp.text}")
        return default


async def upsert_configuracion_general(clave: str, valor) -> bool:
    url = f"{_base_url()}/rest/v1/configuracion_general"
    payload = {"clave": clave, "valor": valor}
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(
            url, json=payload,
            headers={**_headers(), "Prefer": "resolution=merge-duplicates,return=minimal"}
        )
        if resp.status_code in (200, 201, 204):
            return True
        logger.error(f"Error en upsert_configuracion_general({clave}): HTTP {resp.status_code}: {resp.text}")
        return False


async def borrar_chunks_de_property(property_id: str | None) -> None:
    """property_id=None borra los fragmentos globales (info de
    compañía, no atada a una propiedad). Se llama antes de reingestar
    para no acumular fragmentos viejos duplicados."""
    if property_id is None:
        url = f"{_base_url()}/rest/v1/knowledge_chunks?property_id=is.null"
    else:
        url = f"{_base_url()}/rest/v1/knowledge_chunks?property_id=eq.{property_id}"
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.delete(url, headers={**_headers(), "Prefer": "return=minimal"})
        if resp.status_code not in (200, 204):
            logger.error(f"Error borrando chunks previos de {property_id}: HTTP {resp.status_code}: {resp.text}")


async def borrar_chunks_por_categoria(property_id: str | None, categoria: str) -> None:
    """Borra solo los fragmentos de UNA categoría de una propiedad
    (property_id=None: los globales). Lo usa cercanias para regenerar sus
    fragmentos sin reindexar el resto de la propiedad."""
    filtro = "property_id=is.null" if property_id is None else f"property_id=eq.{property_id}"
    url = f"{_base_url()}/rest/v1/knowledge_chunks?{filtro}&categoria=eq.{categoria}"
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.delete(url, headers={**_headers(), "Prefer": "return=minimal"})
        if resp.status_code not in (200, 204):
            logger.error(f"Error borrando chunks '{categoria}' de {property_id}: HTTP {resp.status_code}: {resp.text}")


async def insertar_chunk(
    contenido: str,
    embedding: list[float],
    categoria: str,
    property_id: str | None = None,
    unit_id: str | None = None,
    idioma: str = "es",
    audiencia: str = "admin",
    metadata: dict | None = None,
) -> bool:
    url = f"{_base_url()}/rest/v1/knowledge_chunks"
    payload = [{
        "property_id": property_id,
        "unit_id": unit_id,
        "categoria": categoria,
        "contenido": contenido,
        "embedding": embedding,
        "idioma": idioma,
        "audiencia": audiencia,
        "metadata": metadata or {},
    }]
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(
            url, json=payload,
            headers={**_headers(), "Prefer": "return=minimal"}
        )
        if resp.status_code in (201, 204):
            return True
        logger.error(f"Error insertando chunk: HTTP {resp.status_code}: {resp.text}")
        return False


# ------------------------------------------------------------
# CRUD de propiedades — usado por el panel Admin (app/admin.py)
# ------------------------------------------------------------

async def listar_propiedades_con_datos() -> list[dict]:
    """Como listar_propiedades_resumen, pero incluye `datos` completo —
    la usan tanto el panel Admin (para calcular qué falta cargar) como
    el bot (_detectar_property_y_unidad, en cada mensaje de un huésped).
    Un fallo puntual acá (timeout/hiccup de red) antes solo se logueaba
    y devolvía [] — eso hacía que el bot "no reconociera" la propiedad/
    unidad esa vez aunque la respuesta igual saliera bien (la búsqueda
    semántica es una llamada aparte), bajando la confianza sin razón
    real. Un reintento corto cubre la mayoría de esos hiccups."""
    url = f"{_base_url()}/rest/v1/properties?select=id,nombre,zona,actualizado_en,datos&order=nombre.asc"
    for intento in (1, 2):
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(url, headers=_headers())
                if resp.status_code == 200:
                    return resp.json()
                logger.error(f"Error listando propiedades con datos (intento {intento}): HTTP {resp.status_code}: {resp.text}")
        except httpx.HTTPError as e:
            logger.error(f"Error de red listando propiedades con datos (intento {intento}): {e}")
        if intento == 1:
            await asyncio.sleep(0.5)
    return []


async def listar_propiedades_resumen() -> list[dict]:
    url = f"{_base_url()}/rest/v1/properties?select=id,nombre,zona,actualizado_en&order=nombre.asc"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, headers=_headers())
        if resp.status_code == 200:
            return resp.json()
        logger.error(f"Error listando propiedades: HTTP {resp.status_code}: {resp.text}")
        return []


def _mapa_etiquetas_unidad(filas: list[dict]) -> dict:
    """Arma {(property_id, unit_id): 'Nombre legible'} — combina
    propiedad, número de unidad y nombre de Airbnb, en ese orden, ej.
    'Urban Escalante — 2307 — Experiencia con vistas a la montaña y la
    ciudad'. Si la unidad no tiene título de Airbnb cargado todavía, se
    usa su nombre interno en su lugar. Con una sola unidad, el nombre
    de la propiedad ya alcanza. Recibe `filas` ya traídas (el resultado
    de listar_propiedades_con_datos) en vez de pedirlas de nuevo —
    generar_informe_mensual ya las necesita para otra cosa, así se
    evita una segunda consulta idéntica a la tabla properties."""
    mapa = {}
    for f in filas:
        pid = f["id"]
        datos = f.get("datos") or {}
        nombre_prop = datos.get("name", f["nombre"])
        unidades = datos.get("units", []) or []
        # Si la propiedad tiene VARIAS casas/unidades (ej. Villa Verde -
        # Oasis, con Oasis 1-4) y el mensaje no trajo unit_id (el huésped
        # no dijo cuál casa puntual), el nombre "pelado" de la propiedad se
        # veía IDÉNTICO al de una propiedad de una sola unidad — parecía
        # que esa fila SÍ era una casa específica cuando en realidad es un
        # cajón de "no sabemos cuál de las 4". Se marca explícito para no
        # confundir a quien lee el reporte/dashboard.
        mapa[(pid, None)] = nombre_prop if len(unidades) <= 1 else f"{nombre_prop} (unidad sin especificar)"
        for u in unidades:
            uid = u.get("id")
            if len(unidades) <= 1:
                mapa[(pid, uid)] = nombre_prop
                continue
            numero = u.get("num") or uid
            listing = u.get("listing") or {}
            nombre_airbnb = listing.get("airbnbTitle") or listing.get("title") or u.get("name") or uid
            mapa[(pid, uid)] = f"{nombre_prop} — {numero} — {nombre_airbnb}"
    return mapa


def _color_confianza(pct_alta: float) -> str:
    if pct_alta >= 70:
        return "verde"
    if pct_alta >= 40:
        return "amarillo"
    return "rojo"


def _color_sentimiento(pct_no_negativo: float) -> str:
    if pct_no_negativo >= 80:
        return "verde"
    if pct_no_negativo >= 60:
        return "amarillo"
    return "rojo"


async def generar_informe_mensual(anio: int, mes: int) -> dict:
    """Compatibilidad hacia atrás — informe de UN mes calendario puntual
    (lo usa el informe oficial que se envía por correo). Delega en
    generar_informe_periodo(), la versión genérica para cualquier rango
    de fechas que también usa el Dashboard en vivo con sus filtros de
    3/6/12 meses."""
    desde_dt = datetime(anio, mes, 1, tzinfo=timezone.utc)
    hasta_dt = datetime(anio + 1, 1, 1, tzinfo=timezone.utc) if mes == 12 else datetime(anio, mes + 1, 1, tzinfo=timezone.utc)
    informe = await generar_informe_periodo(desde_dt, hasta_dt)
    informe["anio"] = anio
    informe["mes"] = mes
    return informe


# Tipos de consulta cuya duda puede quedar contestada solo con cargar información
# (precio, horario, ubicación, reglas). Los demás (mantenimiento, limpieza, queja,
# requiere_aprobacion, emergencia...) son situaciones, no datos faltantes: nunca se
# dan por resueltas automáticamente.
TIPOS_REVISABLES_AUTO = ("informativa", "administrativo", "otro", "requiere_aprobacion")


async def generar_informe_periodo(desde_dt: datetime, hasta_dt: datetime, etiqueta_periodo: str | None = None) -> dict:
    """Versión genérica de generar_informe_mensual para un rango
    [desde_dt, hasta_dt) arbitrario — un mes calendario puntual o un
    rango más amplio (3/6/12 meses) para los filtros del Dashboard en
    vivo. Lee historial_archivo (solo filas role='user', que llevan
    tipo_consulta/sentimiento/confianza) y arma los indicadores
    agregados: por tipo, sentimiento, confianza, propiedad Y unidad
    puntual, más el FCR de mantenimiento/limpieza. `anio`/`mes` en el
    resultado quedan fijos al FIN del rango (para nombre de archivo /
    compatibilidad); `periodo_desde/hasta/etiqueta` describen el rango
    real."""
    desde = _iso_url(desde_dt)
    hasta = _iso_url(hasta_dt)

    base_vacia = {
        "periodo_desde": desde_dt.date().isoformat(), "periodo_hasta": hasta_dt.date().isoformat(),
        "periodo_etiqueta": etiqueta_periodo, "anio": hasta_dt.year, "mes": hasta_dt.month,
        "total_consultas": 0, "por_tipo": {}, "por_sentimiento": {},
        "por_confianza": {}, "por_propiedad": {}, "por_unidad": {}, "indices_servicio": {
            "limpieza": {"total_reportes": 0, "resueltos_primera_vez": 0, "pct": None, "por_unidad": []},
            "mantenimiento": {"total_reportes": 0, "resueltos_primera_vez": 0, "pct": None, "por_unidad": []},
        },
        "confianza_baja_por_propiedad": {}, "sentimiento_negativo_por_propiedad": {},
        "confianza_baja_por_unidad": {}, "sentimiento_negativo_por_unidad": {},
        "ejemplos_por_revisar": [], "ejemplos_sentimiento_negativo": [], "rendimiento_por_unidad": [],
        "ejemplos_resueltos_auto": [], "revision_auto": {"resueltas": 0, "sin_revisar": 0},
    }

    url = (
        f"{_base_url()}/rest/v1/historial_archivo"
        f"?creado_en=gte.{desde}&creado_en=lt.{hasta}&role=eq.user"
        f"&select=id,property_id,unit_id,tipo_consulta,sentimiento,confianza,contenido,creado_en"
        f"&order=creado_en.desc"
    )
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(url, headers=_headers())
        if resp.status_code != 200:
            logger.error(f"Error generando informe: HTTP {resp.status_code}: {resp.text}")
            return base_vacia
        filas = resp.json()

    propiedades_con_datos = await listar_propiedades_con_datos()
    propiedades = {p["id"]: p["nombre"] for p in propiedades_con_datos}
    etiquetas_unidad = _mapa_etiquetas_unidad(propiedades_con_datos)

    por_tipo, por_sentimiento, por_confianza, por_propiedad = {}, {}, {}, {}
    confianza_baja_por_propiedad, sentimiento_negativo_por_propiedad = {}, {}
    confianza_baja_por_unidad, sentimiento_negativo_por_unidad, por_unidad = {}, {}, {}
    ejemplos_por_revisar, ejemplos_sentimiento_negativo = [], []
    ejemplos_resueltos_auto = []
    resueltas_auto = sin_revisar = 0
    # Revisión automática: qué consultas de "por revisar" la información actual
    # ya contesta (ver app/revision_auto.py). Si la tabla aún no existe, queda
    # vacío y la lista se comporta como antes.
    ids_revisables = [
        f["id"] for f in filas
        if f.get("confianza") in ("media", "baja") and f.get("tipo_consulta") in TIPOS_REVISABLES_AUTO and f.get("id") is not None
    ]
    estados_revision = await listar_estados_revision(ids_revisables)
    unidades_datos: dict[tuple, dict] = {}
    for f in filas:
        t = f.get("tipo_consulta") or "sin_clasificar"
        s = f.get("sentimiento") or "sin_clasificar"
        c = f.get("confianza") or "sin_clasificar"
        pid = f.get("property_id")
        uid = f.get("unit_id")
        nombre_prop = propiedades.get(pid, pid) or "Sin propiedad identificada"
        etiqueta_u = etiquetas_unidad.get((pid, uid)) or etiquetas_unidad.get((pid, None)) or nombre_prop
        fecha = (f.get("creado_en") or "")[:10]

        por_tipo[t] = por_tipo.get(t, 0) + 1
        por_sentimiento[s] = por_sentimiento.get(s, 0) + 1
        por_confianza[c] = por_confianza.get(c, 0) + 1
        por_propiedad.setdefault(nombre_prop, {})
        por_propiedad[nombre_prop][t] = por_propiedad[nombre_prop].get(t, 0) + 1
        por_unidad.setdefault(etiqueta_u, {})
        por_unidad[etiqueta_u][t] = por_unidad[etiqueta_u].get(t, 0) + 1

        if c == "baja":
            confianza_baja_por_propiedad[nombre_prop] = confianza_baja_por_propiedad.get(nombre_prop, 0) + 1
            confianza_baja_por_unidad[etiqueta_u] = confianza_baja_por_unidad.get(etiqueta_u, 0) + 1
        # "Por revisar": confianza media O baja — más contexto (fecha, tipo
        # y el mensaje real) para poder ir a la conversación y ver si hace
        # falta completar información (ver también vacios_informacion).
        if c in ("media", "baja"):
            estado_rev = estados_revision.get(f.get("id"))
            if estado_rev and estado_rev.get("resultado") == "resuelta":
                resueltas_auto += 1
                if len(ejemplos_resueltos_auto) < 25:
                    ejemplos_resueltos_auto.append({
                        "id": f.get("id"), "propiedad": etiqueta_u, "tipo": t, "fecha": fecha,
                        "mensaje": (f.get("contenido") or "")[:220],
                        "evidencia": estado_rev.get("evidencia"),
                        "revisado_en": estado_rev.get("revisado_en"),
                    })
            else:
                if t in TIPOS_REVISABLES_AUTO and not estado_rev:
                    sin_revisar += 1
                if len(ejemplos_por_revisar) < 25:
                    ejemplos_por_revisar.append({
                        "id": f.get("id"), "propiedad": etiqueta_u, "tipo": t, "confianza": c, "fecha": fecha,
                        "property_id": f.get("property_id"),
                        "mensaje": (f.get("contenido") or "")[:220],
                        "estado_revision": (estado_rev or {}).get("resultado"),
                    })
        if s == "negativo":
            sentimiento_negativo_por_propiedad[nombre_prop] = sentimiento_negativo_por_propiedad.get(nombre_prop, 0) + 1
            sentimiento_negativo_por_unidad[etiqueta_u] = sentimiento_negativo_por_unidad.get(etiqueta_u, 0) + 1
            if len(ejemplos_sentimiento_negativo) < 25:
                ejemplos_sentimiento_negativo.append({
                    "propiedad": etiqueta_u, "tipo": t, "fecha": fecha,
                    "mensaje": (f.get("contenido") or "")[:220],
                })

        clave_unidad = (pid, uid)
        registro = unidades_datos.setdefault(clave_unidad, {"total": 0, "confianza": {}, "sentimiento": {}})
        registro["total"] += 1
        registro["confianza"][c] = registro["confianza"].get(c, 0) + 1
        registro["sentimiento"][s] = registro["sentimiento"].get(s, 0) + 1

    rendimiento_por_unidad = []
    for (pid, uid), datos_u in unidades_datos.items():
        total_u = datos_u["total"]
        alta = datos_u["confianza"].get("alta", 0)
        negativo = datos_u["sentimiento"].get("negativo", 0)
        pct_confianza = round(alta / total_u * 100) if total_u else 0
        pct_sentimiento = round((total_u - negativo) / total_u * 100) if total_u else 0
        etiqueta = (
            etiquetas_unidad.get((pid, uid)) or etiquetas_unidad.get((pid, None))
            or propiedades.get(pid, pid) or "Sin propiedad identificada"
        )
        rendimiento_por_unidad.append({
            "unidad": etiqueta, "total_consultas": total_u,
            "confianza_pct": pct_confianza, "confianza_color": _color_confianza(pct_confianza),
            "sentimiento_pct": pct_sentimiento, "sentimiento_color": _color_sentimiento(pct_sentimiento),
        })
    rendimiento_por_unidad.sort(key=lambda r: r["total_consultas"], reverse=True)

    indices_servicio = await _calcular_indices_servicio(desde_dt, hasta_dt, etiquetas_unidad)

    return {
        "periodo_desde": desde_dt.date().isoformat(), "periodo_hasta": hasta_dt.date().isoformat(),
        "periodo_etiqueta": etiqueta_periodo, "anio": hasta_dt.year, "mes": hasta_dt.month,
        "total_consultas": len(filas),
        "por_tipo": por_tipo, "por_sentimiento": por_sentimiento, "por_confianza": por_confianza,
        "por_propiedad": por_propiedad, "por_unidad": por_unidad, "indices_servicio": indices_servicio,
        "confianza_baja_por_propiedad": confianza_baja_por_propiedad,
        "sentimiento_negativo_por_propiedad": sentimiento_negativo_por_propiedad,
        "confianza_baja_por_unidad": confianza_baja_por_unidad,
        "sentimiento_negativo_por_unidad": sentimiento_negativo_por_unidad,
        "ejemplos_por_revisar": ejemplos_por_revisar,
        "ejemplos_resueltos_auto": ejemplos_resueltos_auto,
        "revision_auto": {"resueltas": resueltas_auto, "sin_revisar": sin_revisar},
        "ejemplos_sentimiento_negativo": ejemplos_sentimiento_negativo,
        "rendimiento_por_unidad": rendimiento_por_unidad,
    }


async def _calcular_indices_servicio(desde_dt: datetime, hasta_dt: datetime, etiquetas_unidad: dict) -> dict:
    """Como el viejo FCR, pero separado en dos índices — limpieza y
    mantenimiento — y con desglose por unidad en cada uno. Un solo
    número mezclando los dos tipos ocultaba cuál de los dos servicios
    necesita atención en qué unidad puntual; esto se lo muestra
    directo al cliente. Para cada tipo: de los reportes del rango
    [desde_dt, hasta_dt), qué % NO tuvo un reporte de seguimiento del
    MISMO tipo, en la MISMA propiedad y unidad, dentro de los 7 días
    siguientes — una proxy de 'se resolvió a la primera', ya que hoy no
    hay un botón de marcar un reporte como resuelto."""
    # Margen de 7 días después del rango, para detectar seguimientos que
    # caen justo después del cierre del período.
    hasta_con_margen = hasta_dt + timedelta(days=7)

    url = (
        f"{_base_url()}/rest/v1/reportes_incidencias"
        f"?creado_en=gte.{_iso_url(desde_dt)}&creado_en=lt.{_iso_url(hasta_con_margen)}"
        f"&select=property_id,unit_id,tipo,creado_en&order=creado_en.asc"
    )
    vacio = {"limpieza": {"total_reportes": 0, "resueltos_primera_vez": 0, "pct": None, "por_unidad": []},
             "mantenimiento": {"total_reportes": 0, "resueltos_primera_vez": 0, "pct": None, "por_unidad": []}}
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(url, headers=_headers())
        if resp.status_code != 200:
            logger.error(f"Error calculando índices de servicio: HTTP {resp.status_code}: {resp.text}")
            return vacio
        filas = resp.json()

    # Se agrupa por propiedad + UNIDAD + tipo — no solo por propiedad. Sin la
    # unidad, dos problemas distintos en dos casas distintas del mismo
    # condominio (ej. Urban Escalante) se contarían como "el mismo problema
    # repitiéndose", bajando el índice de forma artificial.
    grupos: dict[tuple, list] = {}
    for f in filas:
        clave = (f.get("property_id"), f.get("unit_id"), f.get("tipo"))
        grupos.setdefault(clave, []).append(datetime.fromisoformat(f["creado_en"].replace("Z", "+00:00")))

    acumulado_unidad: dict[str, dict[str, dict]] = {"limpieza": {}, "mantenimiento": {}}
    for (pid, uid, tipo), fechas in grupos.items():
        if tipo not in vacio:
            continue  # ignora tipos que no sean limpieza/mantenimiento, si los hubiera
        etiqueta = etiquetas_unidad.get((pid, uid)) or pid or "Sin propiedad identificada"
        fechas.sort()
        for fecha in fechas:
            if not (desde_dt <= fecha < hasta_dt):
                continue
            vacio[tipo]["total_reportes"] += 1
            tiene_seguimiento = any(timedelta(0) < (f2 - fecha) <= timedelta(days=7) for f2 in fechas)
            resuelto = not tiene_seguimiento
            if resuelto:
                vacio[tipo]["resueltos_primera_vez"] += 1
            reg = acumulado_unidad[tipo].setdefault(etiqueta, {"total": 0, "resueltos": 0})
            reg["total"] += 1
            if resuelto:
                reg["resueltos"] += 1

    for tipo in ("limpieza", "mantenimiento"):
        total = vacio[tipo]["total_reportes"]
        vacio[tipo]["pct"] = round(vacio[tipo]["resueltos_primera_vez"] / total * 100) if total else None
        lista = []
        for etiqueta, reg in acumulado_unidad[tipo].items():
            pct_u = round(reg["resueltos"] / reg["total"] * 100) if reg["total"] else 0
            lista.append({
                "unidad": etiqueta, "total_reportes": reg["total"], "resueltos_primera_vez": reg["resueltos"],
                "pct": pct_u, "color": _color_confianza(pct_u),
            })
        lista.sort(key=lambda r: r["total_reportes"], reverse=True)
        vacio[tipo]["por_unidad"] = lista

    return vacio


async def obtener_property(property_id: str) -> dict | None:
    url = f"{_base_url()}/rest/v1/properties?id=eq.{property_id}&select=datos"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, headers=_headers())
        if resp.status_code == 200 and resp.json():
            return resp.json()[0]["datos"]
        return None


async def eliminar_property(property_id: str) -> bool:
    """Los fragmentos de knowledge_chunks se borran solos (FK ON DELETE
    CASCADE) — no hace falta borrarlos aparte."""
    url = f"{_base_url()}/rest/v1/properties?id=eq.{property_id}"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.delete(url, headers={**_headers(), "Prefer": "return=minimal"})
        if resp.status_code in (200, 204):
            return True
        logger.error(f"Error eliminando propiedad {property_id}: HTTP {resp.status_code}: {resp.text}")
        return False


# ------------------------------------------------------------
# Vacíos de información — preguntas que Sofía no pudo responder pero sí
# identificó de qué propiedad se trataba (ver factor_tiene_info en
# main.py). El panel Admin las lista para que el equipo las responda
# una vez; esa respuesta se guarda como campo personalizado de la
# unidad/propiedad y se reindexa — no hace falta re-importar el JSON.
# ------------------------------------------------------------

def _normalizar_texto_simple(texto: str) -> str:
    import re
    import unicodedata
    texto = unicodedata.normalize("NFD", (texto or "").lower())
    texto = "".join(c for c in texto if unicodedata.category(c) != "Mn")
    texto = re.sub(r"[^a-z0-9\s]", " ", texto)
    return re.sub(r"\s+", " ", texto).strip()


async def registrar_vacio_informacion(property_id: str | None, unit_id: str | None, pregunta: str) -> None:
    """Si ya hay un vacío ABIERTO igual (misma propiedad+unidad+pregunta
    normalizada) le suma una detección más; si no, crea uno nuevo. Nunca
    lanza — un fallo acá no debe interrumpir la respuesta al huésped."""
    if not property_id or not (pregunta or "").strip():
        return
    pregunta_norm = _normalizar_texto_simple(pregunta)
    if not pregunta_norm:
        return
    try:
        filtro_unidad = f"&unit_id=eq.{unit_id}" if unit_id else "&unit_id=is.null"
        url_buscar = (
            f"{_base_url()}/rest/v1/vacios_informacion"
            f"?property_id=eq.{property_id}{filtro_unidad}"
            f"&pregunta_normalizada=eq.{quote(pregunta_norm)}&resuelto=eq.false&select=id,veces_detectado&limit=1"
        )
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(url_buscar, headers=_headers())
            existentes = resp.json() if resp.status_code == 200 else []
            ahora = _iso_url(datetime.now(timezone.utc))
            if existentes:
                vacio_id = existentes[0]["id"]
                nuevas_veces = existentes[0]["veces_detectado"] + 1
                url_patch = f"{_base_url()}/rest/v1/vacios_informacion?id=eq.{vacio_id}"
                await client.patch(
                    url_patch,
                    json={"veces_detectado": nuevas_veces, "ultima_vez": ahora, "pregunta": pregunta[:500]},
                    headers={**_headers(), "Prefer": "return=minimal"},
                )
            else:
                url_post = f"{_base_url()}/rest/v1/vacios_informacion"
                await client.post(
                    url_post,
                    json={
                        "property_id": property_id, "unit_id": unit_id,
                        "pregunta": pregunta[:500], "pregunta_normalizada": pregunta_norm,
                    },
                    headers={**_headers(), "Prefer": "return=minimal"},
                )
    except Exception as e:
        logger.error(f"Fallo registrando vacío de información: {e}")


async def listar_vacios_informacion(solo_abiertos: bool = True) -> list[dict]:
    """Trae los vacíos de información con `nombre_propiedad` y
    `etiqueta_unidad` ya resueltos (mismo mapa que usa el informe
    mensual), para que el panel Admin no tenga que pedir las
    propiedades aparte."""
    filtro = "&resuelto=eq.false" if solo_abiertos else ""
    url = (
        f"{_base_url()}/rest/v1/vacios_informacion"
        f"?select=id,property_id,unit_id,pregunta,veces_detectado,primera_vez,ultima_vez,resuelto,respuesta"
        f"{filtro}&order=ultima_vez.desc"
    )
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, headers=_headers())
        if resp.status_code != 200:
            logger.error(f"Error listando vacíos de información: HTTP {resp.status_code}: {resp.text}")
            return []
        filas = resp.json()

    if filas:
        propiedades_con_datos = await listar_propiedades_con_datos()
        propiedades = {p["id"]: p["nombre"] for p in propiedades_con_datos}
        etiquetas_unidad = _mapa_etiquetas_unidad(propiedades_con_datos)
        for f in filas:
            pid, uid = f.get("property_id"), f.get("unit_id")
            f["nombre_propiedad"] = propiedades.get(pid) or pid
            f["etiqueta_unidad"] = etiquetas_unidad.get((pid, uid)) if uid else None
    return filas


async def resolver_vacio_informacion(vacio_id: str, respuesta: str) -> None:
    url = f"{_base_url()}/rest/v1/vacios_informacion?id=eq.{vacio_id}"
    payload = {"resuelto": True, "respuesta": respuesta, "resuelto_en": _iso_url(datetime.now(timezone.utc))}
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.patch(url, json=payload, headers={**_headers(), "Prefer": "return=minimal"})
        if resp.status_code not in (200, 204):
            logger.error(f"Error marcando vacío resuelto {vacio_id}: HTTP {resp.status_code}: {resp.text}")


async def descartar_vacio_informacion(vacio_id: str) -> bool:
    """Borra un vacío de información sin generar respuesta ni campo
    personalizado — para preguntas duplicadas, mal clasificadas, o que
    ya no ameritan guardarse en la base de conocimiento."""
    url = f"{_base_url()}/rest/v1/vacios_informacion?id=eq.{vacio_id}"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.delete(url, headers={**_headers(), "Prefer": "return=minimal"})
        if resp.status_code not in (200, 204):
            logger.error(f"Error descartando vacío {vacio_id}: HTTP {resp.status_code}: {resp.text}")
        return resp.status_code in (200, 204)


# ------------------------------------------------------------
# Campos personalizados — definiciones globales (panel Admin)
# ------------------------------------------------------------

async def listar_campos_personalizados() -> list[dict]:
    url = f"{_base_url()}/rest/v1/custom_field_defs?select=id,etiqueta,tipo,nivel&order=creado_en.asc"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, headers=_headers())
        if resp.status_code == 200:
            return resp.json()
        return []


async def crear_campo_personalizado(field_id: str, etiqueta: str, tipo: str = "texto", nivel: str = "propiedad") -> bool:
    url = f"{_base_url()}/rest/v1/custom_field_defs"
    payload = {"id": field_id, "etiqueta": etiqueta, "tipo": tipo, "nivel": nivel}
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            url, json=payload,
            headers={**_headers(), "Prefer": "resolution=merge-duplicates,return=minimal"}
        )
        if resp.status_code in (200, 201, 204):
            return True
        logger.error(f"Error creando campo personalizado {field_id}: HTTP {resp.status_code}: {resp.text}")
        return False


async def eliminar_campo_personalizado(field_id: str) -> bool:
    url = f"{_base_url()}/rest/v1/custom_field_defs?id=eq.{field_id}"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.delete(url, headers={**_headers(), "Prefer": "return=minimal"})
        return resp.status_code in (200, 204)


# ------------------------------------------------------------
# Reportes de mantenimiento/limpieza (ver app/reportes.py)
# ------------------------------------------------------------

async def obtener_config(clave: str):
    url = f"{_base_url()}/rest/v1/configuracion_general?clave=eq.{clave}&select=valor"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, headers=_headers())
        if resp.status_code == 200 and resp.json():
            return resp.json()[0]["valor"]
        return None


async def obtener_numero_whatsapp(property_id: str | None, tipo: str) -> str | None:
    """Orden de prioridad: 1) campo personalizado de esa propiedad
    puntual (excepción, si algún día hace falta), 2) número guardado
    en Supabase desde el panel Admin (Configuración general — el caso
    normal), 3) variable de entorno en Railway (respaldo, útil antes
    de configurarlo por primera vez desde el panel)."""
    if property_id:
        datos = await obtener_property(property_id)
        if datos:
            campos = datos.get("camposPersonalizados") or {}
            numero_propio = campos.get(f"whatsapp_{tipo}")
            if numero_propio and numero_propio.strip():
                return numero_propio.strip()

    numero_config = await obtener_config(f"whatsapp_{tipo}_default")
    if numero_config:
        return numero_config

    if tipo == "mantenimiento":
        return settings.WHATSAPP_MANTENIMIENTO_DEFAULT or None
    if tipo == "limpieza":
        return settings.WHATSAPP_LIMPIEZA_DEFAULT or None
    return None


async def contar_reportes_recientes(property_id: str, tipo: str, dias: int, unit_id: str | None = None) -> int:
    """Cuenta reportes del mismo tipo en la misma propiedad (y misma unidad,
    si se identificó una puntual), en los últimos `dias` — para detectar
    problemas recurrentes (ej. el mismo aire acondicionado fallando varias
    veces en la semana). Filtrar también por unidad evita mezclar dos
    problemas distintos en dos casas distintas del mismo condominio."""
    if not property_id:
        return 0
    desde = _iso_url(datetime.now(timezone.utc) - timedelta(days=dias))
    filtro_unidad = f"&unit_id=eq.{unit_id}" if unit_id else "&unit_id=is.null"
    url = (
        f"{_base_url()}/rest/v1/reportes_incidencias"
        f"?property_id=eq.{property_id}&tipo=eq.{tipo}&creado_en=gte.{desde}{filtro_unidad}&select=id"
    )
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, headers=_headers())
        if resp.status_code == 200:
            return len(resp.json())
        logger.error(f"Error contando reportes recientes: HTTP {resp.status_code}: {resp.text}")
        return 0


async def obtener_chat_telegram_reportes(property_id: str | None, unit_id: str | None, tipo: str) -> str | None:
    """Chat de Telegram configurado para mandar reportes automáticos de
    ese tipo (mantenimiento/limpieza/administrativo) en esa unidad —
    campo personalizado 'telegram_chat_{tipo}', a nivel de unidad
    primero (si esa unidad puntual tiene su propio grupo) y si no, a
    nivel de propiedad (un solo grupo para todo el condominio). Por
    tipo, igual que los números de WhatsApp — mantenimiento, limpieza
    y administrativo suelen atenderlos personas distintas. None si no
    hay ninguno configurado — en ese caso el reporte sigue el camino
    de siempre (WhatsApp manual)."""
    if not property_id:
        return None
    datos = await obtener_property(property_id)
    if not datos:
        return None
    clave = f"telegram_chat_{tipo}"

    if unit_id:
        for u in datos.get("units", []) or []:
            if u.get("id") == unit_id:
                valor = (u.get("camposPersonalizados") or {}).get(clave)
                if valor and str(valor).strip():
                    return str(valor).strip()
                break

    valor_prop = (datos.get("camposPersonalizados") or {}).get(clave)
    if valor_prop and str(valor_prop).strip():
        return str(valor_prop).strip()
    return None


async def crear_reporte(
    telegram_chat_id: str, tipo: str, property_id: str | None, nombre_propiedad: str | None,
    detalle: str, numero_destino: str | None, minutos_espera: int, unit_id: str | None = None,
) -> str | None:
    enviar_en = (datetime.now(timezone.utc) + timedelta(minutes=minutos_espera)).isoformat()
    url = f"{_base_url()}/rest/v1/reportes_incidencias"
    payload = {
        "telegram_chat_id": str(telegram_chat_id),
        "tipo": tipo,
        "property_id": property_id,
        "unit_id": unit_id,
        "nombre_propiedad": nombre_propiedad,
        "detalle": detalle,
        "numero_destino": numero_destino,
        "estado": "pendiente" if numero_destino else "sin_destino",
        "enviar_en": enviar_en,
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(url, json=payload, headers={**_headers(), "Prefer": "return=representation"})
        if resp.status_code == 201:
            return resp.json()[0]["id"]
        logger.error(f"Error creando reporte: HTTP {resp.status_code}: {resp.text}")
        return None


async def obtener_reporte(report_id: str) -> dict | None:
    url = f"{_base_url()}/rest/v1/reportes_incidencias?id=eq.{report_id}&select=*"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, headers=_headers())
        if resp.status_code == 200 and resp.json():
            return resp.json()[0]
        return None


async def actualizar_estado_reporte(report_id: str, estado: str) -> None:
    url = f"{_base_url()}/rest/v1/reportes_incidencias?id=eq.{report_id}"
    async with httpx.AsyncClient(timeout=15.0) as client:
        await client.patch(url, json={"estado": estado}, headers={**_headers(), "Prefer": "return=minimal"})


async def obtener_reportes_pendientes() -> list[dict]:
    """Usado al arrancar el proceso, para no perder reportes que
    quedaron esperando si Railway se reinició."""
    url = f"{_base_url()}/rest/v1/reportes_incidencias?estado=eq.pendiente&select=*"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, headers=_headers())
        if resp.status_code == 200:
            return resp.json()
        return []


# ------------------------------------------------------------
# Accesos temporales para huéspedes (ver app/public.py)
# ------------------------------------------------------------

async def crear_acceso_temporal(property_id: str, horas: int, unit_id: str | None = None) -> str | None:
    import secrets
    token = secrets.token_urlsafe(18)
    expira_en = (datetime.now(timezone.utc) + timedelta(hours=horas)).isoformat()
    url = f"{_base_url()}/rest/v1/accesos_temporales"
    payload = {"token": token, "property_id": property_id, "unit_id": unit_id, "expira_en": expira_en}
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(url, json=payload, headers={**_headers(), "Prefer": "return=minimal"})
        if resp.status_code in (200, 201, 204):
            return token
        logger.error(f"Error creando acceso temporal para {property_id}: HTTP {resp.status_code}: {resp.text}")
        return None


async def obtener_acceso_temporal(token: str) -> dict | None:
    url = f"{_base_url()}/rest/v1/accesos_temporales?token=eq.{token}&select=*"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, headers=_headers())
        if resp.status_code == 200 and resp.json():
            return resp.json()[0]
        return None


async def registrar_uso_acceso_temporal(token: str, usos_actuales: int) -> None:
    url = f"{_base_url()}/rest/v1/accesos_temporales?token=eq.{token}"
    async with httpx.AsyncClient(timeout=15.0) as client:
        await client.patch(url, json={"usos": usos_actuales + 1}, headers={**_headers(), "Prefer": "return=minimal"})


# ------------------------------------------------------------
# Guía externa sincronizada (ver app/fuente_externa.py) — se guarda
# aparte de los campos curados a mano, nunca los pisa.
# ------------------------------------------------------------

async def guardar_guia_externa(property_id: str, guia_data: dict) -> bool:
    prop = await obtener_property(property_id)
    if not prop:
        return False
    prop["guiaExterna"] = {**guia_data, "sincronizado_en": datetime.now(timezone.utc).isoformat()}
    return await upsert_property(
        property_id, prop.get("name", property_id), prop.get("group"),
        prop.get("zone"), prop.get("owner"), prop,
    )




async def borrar_historial_antiguo(dias: int) -> None:
    """Borra del historial 'caliente' lo más viejo que `dias` — ya no
    hace falta archivar antes, porque cada turno ya se guardó en
    historial_archivo al momento de crearse (ver
    guardar_mensaje_historial). Se llama al arrancar el proceso."""
    limite = _iso_url(datetime.now(timezone.utc) - timedelta(days=dias))
    url = f"{_base_url()}/rest/v1/historial_conversacion?creado_en=lt.{limite}"
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.delete(url, headers={**_headers(), "Prefer": "return=minimal"})
        if resp.status_code not in (200, 204):
            logger.error(f"Error limpiando historial antiguo: HTTP {resp.status_code}: {resp.text}")


async def borrar_historial_archivo_antiguo(dias: int) -> None:
    """El histórico permanente también se purga eventualmente (default
    ~4 meses) — borrado final, sin copiar a ningún otro lado. Se llama
    al arrancar el proceso."""
    limite = _iso_url(datetime.now(timezone.utc) - timedelta(days=dias))
    url = f"{_base_url()}/rest/v1/historial_archivo?creado_en=lt.{limite}"
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.delete(url, headers={**_headers(), "Prefer": "return=minimal"})
        if resp.status_code not in (200, 204):
            logger.error(f"Error limpiando historial_archivo antiguo: HTTP {resp.status_code}: {resp.text}")


async def borrar_reportes_antiguos(dias: int) -> None:
    """reportes_incidencias también se purga (default ~4 meses) — son
    registros operativos de corto plazo, no hace falta conservarlos
    para siempre (el conteo de recurrencia solo mira los últimos 7
    días de todos modos). Se llama al arrancar el proceso."""
    limite = _iso_url(datetime.now(timezone.utc) - timedelta(days=dias))
    url = f"{_base_url()}/rest/v1/reportes_incidencias?creado_en=lt.{limite}"
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.delete(url, headers={**_headers(), "Prefer": "return=minimal"})
        if resp.status_code not in (200, 204):
            logger.error(f"Error limpiando reportes_incidencias antiguos: HTTP {resp.status_code}: {resp.text}")


async def borrar_accesos_temporales_antiguos(dias: int) -> None:
    """accesos_temporales (links de 24h para huéspedes) también se
    purga (default ~4 meses) — mucho después de que cualquier token
    haya vencido, así que es solo limpieza de la tabla. Se llama al
    arrancar el proceso."""
    limite = _iso_url(datetime.now(timezone.utc) - timedelta(days=dias))
    url = f"{_base_url()}/rest/v1/accesos_temporales?creado_en=lt.{limite}"
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.delete(url, headers={**_headers(), "Prefer": "return=minimal"})
        if resp.status_code not in (200, 204):
            logger.error(f"Error limpiando accesos_temporales antiguos: HTTP {resp.status_code}: {resp.text}")


# ------------------------------------------------------------
# Historial de conversación
# ------------------------------------------------------------

async def borrar_historial_de_unidad(telegram_id: str, property_id: str, unit_id: str | None) -> None:
    """Se llama cuando un huésped se despide/avisa que ya salió: borra
    el historial 'caliente' de esa propiedad/unidad puntual — no hace
    falta archivar antes, porque cada turno ya quedó guardado en
    historial_archivo al momento de crearse. Así la conversación del
    próximo huésped en esa misma casa no arrastra reclamos o
    situaciones de quien ya se fue, y nada se pierde para siempre."""
    filtro_unidad = f"unit_id=eq.{unit_id}" if unit_id else "unit_id=is.null"
    url = (
        f"{_base_url()}/rest/v1/historial_conversacion"
        f"?telegram_id=eq.{telegram_id}&property_id=eq.{property_id}&{filtro_unidad}"
    )
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.delete(url, headers={**_headers(), "Prefer": "return=minimal"})
        if resp.status_code not in (200, 204):
            logger.error(f"Error borrando historial de unidad tras despedida: HTTP {resp.status_code}: {resp.text}")


async def obtener_historial_conversacion(telegram_id: str, property_id: str | None, unit_id: str | None = None, limite: int = 6) -> list[dict]:
    """Solo trae turnos anteriores de la MISMA propiedad Y MISMA unidad
    detectada (o turnos igual de 'sin propiedad/unidad detectada' si
    vienen en None) — evita que el contexto de una casa (o de una
    unidad puntual dentro de un condominio) se filtre a la respuesta
    de otra cuando el admin salta de un tema a otro en el mismo chat."""
    filtro_propiedad = f"property_id=eq.{property_id}" if property_id else "property_id=is.null"
    filtro_unidad = f"unit_id=eq.{unit_id}" if unit_id else "unit_id=is.null"
    url = (
        f"{_base_url()}/rest/v1/historial_conversacion"
        f"?telegram_id=eq.{telegram_id}&{filtro_propiedad}&{filtro_unidad}&order=creado_en.desc&limit={limite}"
    )
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, headers=_headers())
        if resp.status_code == 200:
            filas = resp.json()
            filas.reverse()
            return [
                {"role": f["role"], "parts": [{"text": f["contenido"]}]}
                for f in filas
            ]
        return []


async def guardar_mensaje_historial(
    telegram_id: str, rol: str, contenido: str,
    property_id: str | None = None, unit_id: str | None = None,
    tipo_consulta: str | None = None, sentimiento: str | None = None, confianza: str | None = None,
    telegram_message_id: int | None = None,
) -> None:
    """Guarda el turno en LAS DOS tablas al mismo tiempo — el 'caliente'
    (para el contexto en vivo del bot, se borra a los 4 días) y el
    'histórico' (para análisis/informe mensual, se borra a los 4
    meses). Así nunca depende de que algo se "evicte" del caliente
    para quedar respaldado — queda archivado desde el primer momento.

    telegram_message_id solo se guarda en el histórico (rol='model') —
    es el id del mensaje que Telegram le asignó al borrador del bot, y
    permite reconocer después, cuando el admin le hace "reply", a cuál
    borrador puntual está corrigiendo (ver obtener_historial_por_message_id)."""
    ahora = datetime.now(timezone.utc).isoformat()
    payload_base = {
        "telegram_id": telegram_id, "role": rol, "contenido": contenido,
        "property_id": property_id, "unit_id": unit_id,
        "tipo_consulta": tipo_consulta, "sentimiento": sentimiento, "confianza": confianza,
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            f"{_base_url()}/rest/v1/historial_conversacion", json=payload_base,
            headers={**_headers(), "Prefer": "return=minimal"},
        )
        if resp.status_code not in (200, 201, 204):
            logger.error(f"Error guardando turno de historial (caliente): HTTP {resp.status_code}: {resp.text}")

        payload_archivo = {**payload_base, "creado_en": ahora}
        if telegram_message_id is not None:
            payload_archivo["telegram_message_id"] = telegram_message_id
        resp2 = await client.post(
            f"{_base_url()}/rest/v1/historial_archivo", json=payload_archivo,
            headers={**_headers(), "Prefer": "return=minimal"},
        )
        if resp2.status_code not in (200, 201, 204):
            logger.error(f"Error guardando turno de historial (histórico): HTTP {resp2.status_code}: {resp2.text}")


async def obtener_historial_por_message_id(telegram_message_id: int) -> dict | None:
    """Busca el borrador del bot (rol='model') que Telegram identificó con
    ese message_id — se usa cuando el admin le hace 'reply' a un mensaje
    del bot para corregirlo (Fase 1 de autoaprendizaje por retrieval)."""
    url = (
        f"{_base_url()}/rest/v1/historial_archivo"
        f"?telegram_message_id=eq.{telegram_message_id}&role=eq.model"
        f"&select=id,telegram_id,contenido,property_id,unit_id,creado_en,respuesta_editada&limit=1"
    )
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, headers=_headers())
        if resp.status_code == 200:
            filas = resp.json()
            return filas[0] if filas else None
        logger.error(f"Error buscando historial por message_id: HTTP {resp.status_code}: {resp.text}")
        return None


async def obtener_pregunta_anterior(telegram_id: str, antes_de: str) -> str | None:
    """Trae el texto del último mensaje del HUÉSPED (rol='user') anterior a
    una fecha dada — se usa para recuperar la pregunta original cuando una
    corrección del admin resulta ser 'información faltante' que hay que
    rutear al mismo lugar que un vacío de información detectado en vivo."""
    url = (
        f"{_base_url()}/rest/v1/historial_archivo"
        f"?telegram_id=eq.{telegram_id}&role=eq.user&creado_en=lt.{antes_de}"
        f"&order=creado_en.desc&select=contenido&limit=1"
    )
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, headers=_headers())
        if resp.status_code == 200:
            filas = resp.json()
            return filas[0]["contenido"] if filas else None
        return None


async def guardar_correccion_admin(historial_id: int, texto_editado: str) -> None:
    """Guarda en el borrador original (historial_archivo) el texto final
    que el admin efectivamente mandó, como reply — deja registrado que
    hubo una corrección y con qué se reemplazó."""
    url = f"{_base_url()}/rest/v1/historial_archivo?id=eq.{historial_id}"
    payload = {
        "respuesta_editada": texto_editado,
        "editada_en": _iso_url(datetime.now(timezone.utc)),
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.patch(url, json=payload, headers={**_headers(), "Prefer": "return=minimal"})
        if resp.status_code not in (200, 204):
            logger.error(f"Error guardando corrección del admin: HTTP {resp.status_code}: {resp.text}")


async def registrar_correccion_estilo(
    property_id: str | None, unit_id: str | None, texto_original: str, texto_editado: str,
) -> None:
    """Guarda una corrección de ESTILO (no de información) para revisión
    manual posterior (panel de Correcciones, aparte de Admin/Dashboard) —
    NUNCA se usa sola para cambiar respuestas en vivo: eso (Fase 3) requiere
    que un admin la apruebe explícitamente primero (columna 'aprobada',
    default false)."""
    try:
        url = f"{_base_url()}/rest/v1/correcciones_estilo"
        payload = {
            "property_id": property_id, "unit_id": unit_id,
            "texto_original": texto_original[:2000], "texto_editado": texto_editado[:2000],
        }
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(url, json=payload, headers={**_headers(), "Prefer": "return=minimal"})
            if resp.status_code not in (200, 201, 204):
                logger.error(f"Error guardando corrección de estilo: HTTP {resp.status_code}: {resp.text}")
    except Exception as e:
        logger.error(f"Fallo registrando corrección de estilo: {e}")


# ------------------------------------------------------------
# Panel de Correcciones (Fases 3-4) — aprobación humana de correcciones de
# estilo y retrieval de las ya aprobadas. Vive separado de vacios_informacion
# y del informe mensual a propósito: es su propia cola de revisión.
# ------------------------------------------------------------

async def listar_correcciones_estilo(estado: str = "pendientes") -> list[dict]:
    """estado: 'pendientes' (sin aprobar ni descartar, default),
    'aprobadas', 'descartadas' o 'todas'. Resuelve nombre_propiedad y
    etiqueta_unidad igual que listar_vacios_informacion, para que el panel
    no tenga que pedir las propiedades aparte."""
    if estado == "pendientes":
        filtro = "&aprobada=eq.false&descartada=eq.false"
    elif estado == "aprobadas":
        filtro = "&aprobada=eq.true"
    elif estado == "descartadas":
        filtro = "&descartada=eq.true"
    else:
        filtro = ""
    url = (
        f"{_base_url()}/rest/v1/correcciones_estilo"
        f"?select=id,property_id,unit_id,texto_original,texto_editado,aprobada,aprobada_en,"
        f"descartada,descartada_en,creado_en{filtro}&order=creado_en.desc"
    )
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, headers=_headers())
        if resp.status_code != 200:
            logger.error(f"Error listando correcciones de estilo: HTTP {resp.status_code}: {resp.text}")
            return []
        filas = resp.json()

    if filas:
        propiedades_con_datos = await listar_propiedades_con_datos()
        propiedades = {p["id"]: p["nombre"] for p in propiedades_con_datos}
        etiquetas_unidad = _mapa_etiquetas_unidad(propiedades_con_datos)
        for f in filas:
            pid, uid = f.get("property_id"), f.get("unit_id")
            f["nombre_propiedad"] = propiedades.get(pid) or pid
            f["etiqueta_unidad"] = etiquetas_unidad.get((pid, uid)) if uid else None
    return filas


async def obtener_correccion_estilo(correccion_id: int) -> dict | None:
    url = (
        f"{_base_url()}/rest/v1/correcciones_estilo?id=eq.{correccion_id}"
        f"&select=id,texto_original,texto_editado,aprobada,descartada&limit=1"
    )
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, headers=_headers())
        if resp.status_code == 200:
            filas = resp.json()
            return filas[0] if filas else None
        return None


async def aprobar_correccion_estilo(correccion_id: int, embedding: list[float]) -> None:
    """Marca la corrección como aprobada Y le guarda el embedding en el
    mismo paso — sin embedding no entra nunca en buscar_correcciones_estilo_
    aprobadas, así que una corrección 'aprobada' sin este paso simplemente
    no se usaría en vivo (falla segura)."""
    url = f"{_base_url()}/rest/v1/correcciones_estilo?id=eq.{correccion_id}"
    payload = {
        "aprobada": True, "aprobada_en": _iso_url(datetime.now(timezone.utc)),
        "embedding": embedding,
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.patch(url, json=payload, headers={**_headers(), "Prefer": "return=minimal"})
        if resp.status_code not in (200, 204):
            logger.error(f"Error aprobando corrección de estilo {correccion_id}: HTTP {resp.status_code}: {resp.text}")


async def descartar_correccion_estilo(correccion_id: int) -> None:
    url = f"{_base_url()}/rest/v1/correcciones_estilo?id=eq.{correccion_id}"
    payload = {"descartada": True, "descartada_en": _iso_url(datetime.now(timezone.utc))}
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.patch(url, json=payload, headers={**_headers(), "Prefer": "return=minimal"})
        if resp.status_code not in (200, 204):
            logger.error(f"Error descartando corrección de estilo {correccion_id}: HTTP {resp.status_code}: {resp.text}")


async def buscar_correcciones_estilo_aprobadas(embedding: list[float], match_count: int = 2) -> list[dict]:
    """Retrieval en vivo (Fase 3): trae las correcciones de estilo YA
    APROBADAS por un admin más parecidas semánticamente a la consulta
    actual, para inyectarlas como ejemplos de tono en el prompt. Nunca
    devuelve nada que no haya pasado por aprobar_correccion_estilo."""
    url = f"{_base_url()}/rest/v1/rpc/buscar_correcciones_estilo_aprobadas"
    payload = {"query_embedding": embedding, "match_count": match_count}
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(url, json=payload, headers=_headers())
        if resp.status_code == 200:
            return resp.json()
        logger.error(f"Error en buscar_correcciones_estilo_aprobadas: HTTP {resp.status_code}: {resp.text}")
        return []


# ------------------------------------------------------------
# Export estático — usado por scripts/generar_json_estatico.py
# ------------------------------------------------------------

async def obtener_todo_para_export() -> dict:
    """Reconstruye exactamente la forma original del propiedades.json:
    {checkInGeneral, checkOutGeneral, general, masterTable, properties:[...]}
    — properties.datos ya es el objeto completo verbatim, así que el
    sitio en React recibe lo mismo que recibía antes, sin cambios.

    Si Supabase todavía no tiene nada cargado (antes de la primera
    importación), esto devuelve una forma "vacía pero segura" — nunca
    None/undefined en los campos que el sitio siempre espera poder leer
    (general.mensajesFrecuentes, general.contactos, etc.) — así el sitio
    no se cae mientras no haya datos, solo se ve vacío."""
    GENERAL_VACIO = {
        "formulario": {"texto": "", "link": "", "linkLabel": ""},
        "comunicacion": None,
        "reservaDirecta": None,
        "mensajesFrecuentes": [],
        "contactos": [],
        "faqs": [],
    }

    async with httpx.AsyncClient(timeout=20.0) as client:
        resp_config = await client.get(
            f"{_base_url()}/rest/v1/configuracion_general?select=clave,valor",
            headers=_headers()
        )
        resp_props = await client.get(
            f"{_base_url()}/rest/v1/properties?select=datos&order=id.asc",
            headers=_headers()
        )
        if resp_config.status_code != 200 or resp_props.status_code != 200:
            logger.error("Error exportando datos para el JSON estático")
            return {}

        config = {fila["clave"]: fila["valor"] for fila in resp_config.json()}
        propiedades = [fila["datos"] for fila in resp_props.json()]

        # masterTable se DERIVA de properties[] en cada export — nunca se
        # guarda por separado — así nunca puede quedar desactualizada
        # cuando se agrega/edita una propiedad (antes era una copia plana
        # mantenida a mano, que se desincronizaba justo en esos casos).
        masterTable_derivado = []
        for p in propiedades:
            for u in p.get("units", []) or []:
                masterTable_derivado.append({
                    "property": p.get("name", ""),
                    "unit": f"{u.get('name', '')} ({u.get('num', '')})".strip(),
                    "pax": u.get("pax", ""),
                    "parqueo": u.get("parqueo", ""),
                    "forms": u.get("forms", "NO"),
                    "correo": u.get("correo", "NO"),
                    "whatsapp": u.get("whatsapp", "NO"),
                    "app": u.get("app", "NO"),
                    "propertyId": p.get("id", ""),
                })

        resultado = {
            "checkInGeneral": config.get("checkInGeneral") or "",
            "checkOutGeneral": config.get("checkOutGeneral") or "",
            "general": config.get("general") or GENERAL_VACIO,
            "masterTable": masterTable_derivado,
            "properties": propiedades,
        }
        # Catálogo de lugares cercanos (aeropuertos, playas, hospitales...):
        # va en el export para que exportar -> importar no lo pierda.
        if isinstance(config.get("lugaresCercanos"), dict):
            resultado["lugaresCercanos"] = config["lugaresCercanos"]
        return resultado


# ------------------------------------------------------------
# Retroalimentación — calificación 👍/👎 de las respuestas del bot desde
# Telegram (tabla respuestas_feedback). Todo es "mejor esfuerzo": si la
# tabla no existe todavía o Supabase falla, el bot sigue respondiendo
# normal, solo sin botones de calificación.
# ------------------------------------------------------------

_COLUMNAS_FEEDBACK = (
    "id,creado_en,telegram_id,chat_id,historial_message_id,prompt_message_id,property_id,unit_id,"
    "pregunta,respuesta_bot,confianza,tipo_consulta,calificacion,motivo,respuesta_sugerida,"
    "calificado_en,estado"
)


async def registrar_feedback(
    telegram_id: str, chat_id: int, historial_message_id: int | None,
    property_id: str | None, unit_id: str | None, pregunta: str, respuesta_bot: str,
    confianza: str | None, tipo_consulta: str | None,
) -> int | None:
    """Crea la fila (sin calificar) de una respuesta del bot y devuelve su
    id, que viaja en el callback_data de los botones. None si falla."""
    payload = {
        "telegram_id": telegram_id, "chat_id": chat_id, "historial_message_id": historial_message_id,
        "property_id": property_id, "unit_id": unit_id,
        "pregunta": (pregunta or "")[:4000], "respuesta_bot": (respuesta_bot or "")[:4000],
        "confianza": confianza, "tipo_consulta": tipo_consulta,
    }
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{_base_url()}/rest/v1/respuestas_feedback", json=payload,
                headers={**_headers(), "Prefer": "return=representation"},
            )
            if resp.status_code in (200, 201):
                filas = resp.json()
                return filas[0]["id"] if filas else None
            logger.error(f"Error registrando feedback: HTTP {resp.status_code}: {resp.text}")
    except Exception as e:
        logger.error(f"Fallo registrando feedback: {e}")
    return None


async def actualizar_feedback(feedback_id: int, campos: dict, solo_sin_calificar: bool = False) -> bool:
    """PATCH de una fila de feedback. Con solo_sin_calificar=True solo
    actualiza si todavía no tenía calificación (evita pisar una calificación
    previa con un doble toque). Devuelve True si se modificó una fila."""
    filtro = f"id=eq.{feedback_id}" + ("&calificacion=is.null" if solo_sin_calificar else "")
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.patch(
                f"{_base_url()}/rest/v1/respuestas_feedback?{filtro}", json=campos,
                headers={**_headers(), "Prefer": "return=representation"},
            )
            if resp.status_code in (200, 204):
                return bool(resp.json()) if resp.status_code == 200 else True
            logger.error(f"Error actualizando feedback {feedback_id}: HTTP {resp.status_code}: {resp.text}")
    except Exception as e:
        logger.error(f"Fallo actualizando feedback {feedback_id}: {e}")
    return False


async def vaciar_buenas_antiguas(antes_de: datetime) -> int:
    """Quita el texto (pregunta y respuesta) de las respuestas BUENAS anteriores a
    `antes_de`. La fila queda con calificación, fecha y casa, para que el conteo y
    el gráfico de comportamiento del bot no pierdan historia. Devuelve cuántas vació."""
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.patch(
                f"{_base_url()}/rest/v1/respuestas_feedback?calificacion=eq.buena"
                f"&creado_en=lt.{_iso_url(antes_de)}&pregunta=neq.",
                json={"pregunta": "", "respuesta_bot": ""},
                headers={**_headers(), "Prefer": "return=representation"},
            )
            if resp.status_code == 200:
                return len(resp.json())
            logger.error(f"Error vaciando buenas antiguas: HTTP {resp.status_code}: {resp.text}")
    except Exception as e:
        logger.error(f"Fallo vaciando buenas antiguas: {e}")
    return 0


async def eliminar_feedback(feedback_id: int) -> bool:
    """Borra una fila de feedback (pruebas o respuestas que no se van a trabajar).
    Devuelve True si existía y se borró."""
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.delete(
                f"{_base_url()}/rest/v1/respuestas_feedback?id=eq.{int(feedback_id)}",
                headers={**_headers(), "Prefer": "return=representation"},
            )
            if resp.status_code == 200:
                return bool(resp.json())
            logger.error(f"Error borrando feedback {feedback_id}: HTTP {resp.status_code}: {resp.text}")
    except Exception as e:
        logger.error(f"Fallo borrando feedback {feedback_id}: {e}")
    return False


async def obtener_feedback(feedback_id: int) -> dict | None:
    url = f"{_base_url()}/rest/v1/respuestas_feedback?id=eq.{feedback_id}&select={_COLUMNAS_FEEDBACK}&limit=1"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, headers=_headers())
        if resp.status_code == 200:
            filas = resp.json()
            return filas[0] if filas else None
        logger.error(f"Error leyendo feedback {feedback_id}: HTTP {resp.status_code}: {resp.text}")
        return None


async def obtener_feedback_por_prompt(prompt_message_id: int) -> dict | None:
    """Fila cuyo mensaje 'escribí la respuesta correcta' tiene ese id."""
    url = f"{_base_url()}/rest/v1/respuestas_feedback?prompt_message_id=eq.{prompt_message_id}&select={_COLUMNAS_FEEDBACK}&limit=1"
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(url, headers=_headers())
            if resp.status_code == 200:
                filas = resp.json()
                return filas[0] if filas else None
    except Exception as e:
        logger.error(f"Fallo buscando feedback por prompt: {e}")
    return None


async def obtener_feedback_por_respuesta(historial_message_id: int) -> dict | None:
    """Fila de la respuesta del bot que Telegram identificó con ese id."""
    url = f"{_base_url()}/rest/v1/respuestas_feedback?historial_message_id=eq.{historial_message_id}&select={_COLUMNAS_FEEDBACK}&limit=1"
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(url, headers=_headers())
            if resp.status_code == 200:
                filas = resp.json()
                return filas[0] if filas else None
    except Exception as e:
        logger.error(f"Fallo buscando feedback por respuesta: {e}")
    return None


async def listar_feedback(
    desde: datetime, columnas: str = _COLUMNAS_FEEDBACK, filtros: str = "", limite: int = 5000,
) -> list[dict]:
    """Filas de feedback desde `desde`, la más reciente primero. PostgREST
    corta en 1000 filas por pedido, así que se pagina."""
    filas: list[dict] = []
    pagina = 1000
    base = (
        f"{_base_url()}/rest/v1/respuestas_feedback?select={columnas}"
        f"&creado_en=gte.{_iso_url(desde)}{filtros}&order=creado_en.desc"
    )
    async with httpx.AsyncClient(timeout=20.0) as client:
        while len(filas) < limite:
            resp = await client.get(
                f"{base}&limit={min(pagina, limite - len(filas))}&offset={len(filas)}", headers=_headers(),
            )
            if resp.status_code != 200:
                logger.error(f"Error listando feedback: HTTP {resp.status_code}: {resp.text}")
                break
            lote = resp.json()
            filas.extend(lote)
            if len(lote) < pagina:
                break
    return filas



# ------------------------------------------------------------
# Revisión automática de "por revisar" (tabla consultas_revision_auto) — ver
# app/revision_auto.py. Todo es mejor esfuerzo: si la tabla no existe todavía,
# las lecturas devuelven vacío y las escrituras solo registran el error.
# ------------------------------------------------------------

def _parsear_fecha(texto: str | None) -> datetime | None:
    if not texto:
        return None
    try:
        return datetime.fromisoformat(texto.replace("Z", "+00:00"))
    except ValueError:
        return None


async def listar_estados_revision(historial_ids: list[int]) -> dict[int, dict]:
    estados: dict[int, dict] = {}
    if not historial_ids:
        return estados
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            for i in range(0, len(historial_ids), 100):
                lote = ",".join(str(x) for x in historial_ids[i:i + 100])
                resp = await client.get(
                    f"{_base_url()}/rest/v1/consultas_revision_auto?historial_id=in.({lote})"
                    f"&select=historial_id,resultado,property_id,evidencia,revisado_en,fijada",
                    headers=_headers(),
                )
                if resp.status_code != 200:
                    logger.warning(f"No se pudieron leer los estados de revisión automática: HTTP {resp.status_code}: {resp.text}")
                    return estados
                for fila in resp.json():
                    estados[fila["historial_id"]] = fila
    except Exception as e:
        logger.warning(f"Fallo leyendo estados de revisión automática: {e}")
    return estados


async def guardar_estado_revision(
    historial_id: int, resultado: str, property_id: str | None, evidencia: str | None, fijada: bool = False,
) -> bool:
    payload = {
        "historial_id": historial_id, "resultado": resultado, "property_id": property_id,
        "evidencia": (evidencia or None) and evidencia[:400], "fijada": fijada,
        "revisado_en": _iso_url(datetime.now(timezone.utc)),
    }
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{_base_url()}/rest/v1/consultas_revision_auto?on_conflict=historial_id", json=payload,
                headers={**_headers(), "Prefer": "resolution=merge-duplicates,return=minimal"},
            )
            if resp.status_code in (200, 201, 204):
                return True
            logger.error(f"Error guardando estado de revisión {historial_id}: HTTP {resp.status_code}: {resp.text}")
    except Exception as e:
        logger.error(f"Fallo guardando estado de revisión {historial_id}: {e}")
    return False


async def listar_consultas_para_revision(desde: datetime, limite: int = 200) -> list[dict]:
    """Consultas de confianza media/baja de tipos revisables, la más reciente primero."""
    tipos = ",".join(TIPOS_REVISABLES_AUTO)
    url = (
        f"{_base_url()}/rest/v1/historial_archivo?role=eq.user&confianza=in.(media,baja)"
        f"&tipo_consulta=in.({tipos})&creado_en=gte.{_iso_url(desde)}"
        f"&select=id,property_id,unit_id,tipo_consulta,contenido,creado_en&order=creado_en.desc&limit={limite}"
    )
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(url, headers=_headers())
        if resp.status_code == 200:
            return resp.json()
        logger.error(f"Error listando consultas para revisión: HTTP {resp.status_code}: {resp.text}")
        return []


async def ultimas_modificaciones() -> tuple[dict[str, datetime], datetime | None]:
    """(última modificación por propiedad, última modificación de la configuración
    general). Sirve para saber si una consulta ya revisada merece otra revisión."""
    por_propiedad: dict[str, datetime] = {}
    general: datetime | None = None
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.get(f"{_base_url()}/rest/v1/properties?select=id,actualizado_en", headers=_headers())
        if resp.status_code == 200:
            for f in resp.json():
                dt = _parsear_fecha(f.get("actualizado_en"))
                if dt:
                    por_propiedad[f["id"]] = dt
        resp = await client.get(
            f"{_base_url()}/rest/v1/configuracion_general?select=actualizado_en&order=actualizado_en.desc&limit=1",
            headers=_headers(),
        )
        if resp.status_code == 200 and resp.json():
            general = _parsear_fecha(resp.json()[0].get("actualizado_en"))
    return por_propiedad, general


async def obtener_consulta_historial(historial_id: int) -> dict | None:
    """Una fila de historial_archivo (id, property_id, unit_id, contenido) o None."""
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.get(
                f"{_base_url()}/rest/v1/historial_archivo?id=eq.{int(historial_id)}"
                f"&select=id,property_id,unit_id,contenido&limit=1",
                headers=_headers(),
            )
        filas = resp.json() if resp.status_code == 200 else []
        return filas[0] if filas else None
    except Exception as e:
        logger.warning(f"No se pudo leer la consulta {historial_id}: {e}")
        return None


# ------------------------------------------------------------
# Multicalendario (app/ical_calendarios.py)
# ------------------------------------------------------------

async def listar_calendarios_ical(solo_activos: bool = False) -> list[dict] | None:
    """Filas de calendarios_ical (incluye `url` y `eventos`). None si falla la lectura."""
    filtro = "&activo=eq.true" if solo_activos else ""
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.get(
                f"{_base_url()}/rest/v1/calendarios_ical?select=*&order=property_id.asc,id.asc{filtro}",
                headers=_headers(),
            )
        if resp.status_code != 200:
            logger.error(f"Error listando calendarios_ical: HTTP {resp.status_code}: {resp.text}")
            return None
        return resp.json()
    except Exception as e:
        logger.error(f"Fallo listando calendarios_ical: {e}")
        return None


async def crear_calendario_ical(property_id: str, unit_id: str, url: str, origen: str) -> dict | None:
    """Crea (o devuelve, si el mismo enlace ya estaba para esa casa) el calendario."""
    headers = {**_headers(), "Prefer": "return=representation,resolution=ignore-duplicates"}
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                f"{_base_url()}/rest/v1/calendarios_ical?on_conflict=property_id,unit_id,url",
                json={"property_id": property_id, "unit_id": unit_id, "url": url, "origen": origen},
                headers=headers,
            )
            if resp.status_code in (200, 201):
                filas = resp.json()
                if filas:
                    return filas[0]
            existente = await client.get(
                f"{_base_url()}/rest/v1/calendarios_ical?property_id=eq.{quote(property_id, safe='')}"
                f"&unit_id=eq.{quote(unit_id, safe='')}&url=eq.{quote(url, safe='')}&select=*",
                headers=_headers(),
            )
            if existente.status_code == 200 and existente.json():
                return existente.json()[0]
            logger.error(f"Error creando calendarios_ical: HTTP {resp.status_code}: {resp.text}")
    except Exception as e:
        logger.error(f"Fallo creando calendarios_ical: {e}")
    return None


async def actualizar_calendario_ical(calendario_id: int, campos: dict) -> bool:
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.patch(
                f"{_base_url()}/rest/v1/calendarios_ical?id=eq.{int(calendario_id)}",
                json=campos,
                headers={**_headers(), "Prefer": "return=minimal"},
            )
        if resp.status_code in (200, 204):
            return True
        logger.error(f"Error actualizando calendarios_ical {calendario_id}: HTTP {resp.status_code}: {resp.text}")
    except Exception as e:
        logger.error(f"Fallo actualizando calendarios_ical {calendario_id}: {e}")
    return False


async def borrar_calendario_ical(calendario_id: int) -> bool:
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.delete(
                f"{_base_url()}/rest/v1/calendarios_ical?id=eq.{int(calendario_id)}",
                headers={**_headers(), "Prefer": "return=minimal"},
            )
        if resp.status_code in (200, 204):
            return True
        logger.error(f"Error borrando calendarios_ical {calendario_id}: HTTP {resp.status_code}: {resp.text}")
    except Exception as e:
        logger.error(f"Fallo borrando calendarios_ical {calendario_id}: {e}")
    return False


async def guardar_foto_calendario(capturado_en: str, reservas: list[dict]) -> bool:
    """Guarda (reemplaza) la foto de Zafiro PM: una sola fila, id=1."""
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"{_base_url()}/rest/v1/calendario_foto?on_conflict=id",
                json={"id": 1, "capturado_en": capturado_en, "reservas": reservas},
                headers={**_headers(), "Prefer": "resolution=merge-duplicates,return=minimal"},
            )
        if resp.status_code in (200, 201, 204):
            return True
        logger.error(f"Error guardando calendario_foto: HTTP {resp.status_code}: {resp.text}")
    except Exception as e:
        logger.error(f"Fallo guardando calendario_foto: {e}")
    return False


async def obtener_foto_calendario() -> dict | None:
    """{capturado_en, reservas} o None si no hay foto cargada (o la tabla no existe todavía)."""
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.get(f"{_base_url()}/rest/v1/calendario_foto?id=eq.1&select=capturado_en,reservas", headers=_headers())
        if resp.status_code == 200 and resp.json():
            return resp.json()[0]
        if resp.status_code != 200:
            logger.warning(f"No se pudo leer calendario_foto: HTTP {resp.status_code}: {resp.text}")
    except Exception as e:
        logger.warning(f"Fallo leyendo calendario_foto: {e}")
    return None


async def listar_entradas_hechas(desde: str) -> list[str] | None:
    """Claves de las entradas marcadas como atendidas con día >= `desde` (YYYY-MM-DD). None si falla la lectura."""
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.get(
                f"{_base_url()}/rest/v1/entradas_hechas?select=clave&dia=gte.{desde}&limit=2000",
                headers=_headers(),
            )
        if resp.status_code != 200:
            logger.error(f"Error listando entradas_hechas: HTTP {resp.status_code}: {resp.text}")
            return None
        return [f["clave"] for f in resp.json()]
    except Exception as e:
        logger.error(f"Fallo listando entradas_hechas: {e}")
        return None


async def marcar_entrada_hecha(clave: str, dia: str, hecha: bool) -> bool:
    """Marca (upsert) o desmarca (delete) una entrada del día."""
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            if hecha:
                resp = await client.post(
                    f"{_base_url()}/rest/v1/entradas_hechas?on_conflict=clave",
                    json={"clave": clave, "dia": dia},
                    headers={**_headers(), "Prefer": "resolution=merge-duplicates,return=minimal"},
                )
            else:
                resp = await client.delete(
                    f"{_base_url()}/rest/v1/entradas_hechas",
                    params={"clave": f"eq.{clave}"},
                    headers={**_headers(), "Prefer": "return=minimal"},
                )
        if resp.status_code in (200, 201, 204):
            return True
        logger.error(f"Error guardando entradas_hechas: HTTP {resp.status_code}: {resp.text}")
    except Exception as e:
        logger.error(f"Fallo guardando entradas_hechas: {e}")
    return False


async def borrar_entradas_hechas_antes(dia: str) -> None:
    """Limpieza: quita las marcas de días anteriores a `dia`."""
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            await client.delete(
                f"{_base_url()}/rest/v1/entradas_hechas",
                params={"dia": f"lt.{dia}"},
                headers={**_headers(), "Prefer": "return=minimal"},
            )
    except Exception as e:
        logger.warning(f"Fallo limpiando entradas_hechas: {e}")


# ------------------------------------------------------------
# Registros de huéspedes (correos de Zafiro PM). Datos sensibles: nunca se registran en logs.
# ------------------------------------------------------------
async def guardar_registro_huesped(registro: dict) -> bool:
    """Upsert por clave: si el huésped reenvía el registro, queda el más reciente."""
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                f"{_base_url()}/rest/v1/registros_huespedes?on_conflict=clave",
                json=registro,
                headers={**_headers(), "Prefer": "resolution=merge-duplicates,return=minimal"},
            )
        if resp.status_code in (200, 201, 204):
            return True
        logger.error(f"Error guardando registros_huespedes: HTTP {resp.status_code}")
    except Exception as e:
        logger.error(f"Fallo guardando registros_huespedes: {type(e).__name__}")
    return False


async def listar_registros_huespedes(entrada_desde: str, entrada_antes: str) -> list[dict] | None:
    """Registros con entrada en [entrada_desde, entrada_antes). None si falla la lectura."""
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.get(
                f"{_base_url()}/rest/v1/registros_huespedes",
                params=[
                    ("select", "clave,property_id,unit_id,casa,entrada,salida,recibido_en,datos"),
                    ("entrada", f"gte.{entrada_desde}"),
                    ("entrada", f"lt.{entrada_antes}"),
                    ("order", "entrada.asc"),
                    ("limit", "500"),
                ],
                headers=_headers(),
            )
        if resp.status_code != 200:
            logger.error(f"Error listando registros_huespedes: HTTP {resp.status_code}")
            return None
        return resp.json()
    except Exception as e:
        logger.error(f"Fallo listando registros_huespedes: {type(e).__name__}")
        return None


async def borrar_registros_huespedes_antes(entrada: str) -> None:
    """Retención: borra los registros cuya fecha de entrada es anterior a `entrada` (YYYY-MM-DD). Los futuros se conservan."""
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            await client.delete(
                f"{_base_url()}/rest/v1/registros_huespedes",
                params={"entrada": f"lt.{entrada}"},
                headers={**_headers(), "Prefer": "return=minimal"},
            )
    except Exception as e:
        logger.warning(f"Fallo limpiando registros_huespedes: {type(e).__name__}")


async def guardar_pago_pendiente(pago: dict) -> bool:
    """Upsert por clave: cada aviso nuevo del mismo pago actualiza el anterior."""
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                f"{_base_url()}/rest/v1/pagos_pendientes?on_conflict=clave",
                json=pago,
                headers={**_headers(), "Prefer": "resolution=merge-duplicates,return=minimal"},
            )
        if resp.status_code in (200, 201, 204):
            return True
        logger.error(f"Error guardando pagos_pendientes: HTTP {resp.status_code}")
    except Exception as e:
        logger.error(f"Fallo guardando pagos_pendientes: {type(e).__name__}")
    return False


async def listar_pagos_pendientes(entrada_desde: str) -> list[dict] | None:
    """Pagos pendientes con entrada desde `entrada_desde` (YYYY-MM-DD). None si falla la lectura."""
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.get(
                f"{_base_url()}/rest/v1/pagos_pendientes",
                params=[
                    ("select", "clave,property_id,unit_id,casa,huesped,entrada,monto,moneda,canal,recibido_en"),
                    ("entrada", f"gte.{entrada_desde}"),
                    ("order", "entrada.asc"),
                    ("limit", "200"),
                ],
                headers=_headers(),
            )
        if resp.status_code != 200:
            logger.error(f"Error listando pagos_pendientes: HTTP {resp.status_code}")
            return None
        return resp.json()
    except Exception as e:
        logger.error(f"Fallo listando pagos_pendientes: {type(e).__name__}")
        return None


async def borrar_pago_pendiente(clave: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.delete(
                f"{_base_url()}/rest/v1/pagos_pendientes",
                params={"clave": f"eq.{clave}"},
                headers={**_headers(), "Prefer": "return=minimal"},
            )
        return resp.status_code in (200, 204)
    except Exception as e:
        logger.error(f"Fallo borrando pagos_pendientes: {type(e).__name__}")
        return False


async def borrar_pagos_pendientes_antes(entrada: str) -> None:
    """Retención: borra los pagos pendientes cuya entrada es anterior a `entrada` (YYYY-MM-DD)."""
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            await client.delete(
                f"{_base_url()}/rest/v1/pagos_pendientes",
                params={"entrada": f"lt.{entrada}"},
                headers={**_headers(), "Prefer": "return=minimal"},
            )
    except Exception as e:
        logger.warning(f"Fallo limpiando pagos_pendientes: {type(e).__name__}")


async def guardar_aviso_correo(aviso: dict) -> bool:
    """Upsert por clave (derivada del Message-ID): un mismo correo no genera dos avisos."""
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                f"{_base_url()}/rest/v1/avisos_correo?on_conflict=clave",
                json=aviso,
                headers={**_headers(), "Prefer": "resolution=merge-duplicates,return=minimal"},
            )
        if resp.status_code in (200, 201, 204):
            return True
        logger.error(f"Error guardando avisos_correo: HTTP {resp.status_code}")
    except Exception as e:
        logger.error(f"Fallo guardando avisos_correo: {type(e).__name__}")
    return False


async def listar_avisos_correo(recibido_desde: str) -> list[dict] | None:
    """Avisos recibidos desde `recibido_desde` (ISO). None si falla la lectura."""
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.get(
                f"{_base_url()}/rest/v1/avisos_correo",
                params=[
                    ("select", "clave,tipo,asunto,recibido_en"),
                    ("recibido_en", f"gte.{recibido_desde}"),
                    ("order", "recibido_en.desc"),
                    ("limit", "100"),
                ],
                headers=_headers(),
            )
        if resp.status_code != 200:
            logger.error(f"Error listando avisos_correo: HTTP {resp.status_code}")
            return None
        return resp.json()
    except Exception as e:
        logger.error(f"Fallo listando avisos_correo: {type(e).__name__}")
        return None


async def borrar_aviso_correo(clave: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.delete(
                f"{_base_url()}/rest/v1/avisos_correo",
                params={"clave": f"eq.{clave}"},
                headers={**_headers(), "Prefer": "return=minimal"},
            )
        return resp.status_code in (200, 204)
    except Exception as e:
        logger.error(f"Fallo borrando avisos_correo: {type(e).__name__}")
        return False


async def borrar_avisos_correo_antes(recibido: str) -> None:
    """Retención: borra los avisos recibidos antes de `recibido` (ISO)."""
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            await client.delete(
                f"{_base_url()}/rest/v1/avisos_correo",
                params={"recibido_en": f"lt.{recibido}"},
                headers={**_headers(), "Prefer": "return=minimal"},
            )
    except Exception as e:
        logger.warning(f"Fallo limpiando avisos_correo: {type(e).__name__}")

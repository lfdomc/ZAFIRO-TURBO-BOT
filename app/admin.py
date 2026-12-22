import asyncio
import logging
import httpx
from datetime import datetime, timezone, timedelta
from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import Response

from app.config import settings
from app import supabase_client, property_service, state, fuente_externa, completitud, email_client, graficos_informe, cercanias, airbnb_vacios, revision_auto

logger = logging.getLogger("admin")
router = APIRouter()


def _verificar_admin_key(x_admin_key: str | None):
    if not settings.ADMIN_API_KEY:
        raise HTTPException(status_code=500, detail="ADMIN_API_KEY no está configurada en el backend.")
    if x_admin_key != settings.ADMIN_API_KEY:
        raise HTTPException(status_code=403, detail="X-Admin-Key inválida o ausente.")


async def _disparar_redeploy_sitio():
    """Fire-and-forget: si hay un Deploy Hook de Vercel configurado, lo
    llama para que el sitio se regenere solo (trae el JSON fresco desde
    /export/propiedades.json). Un fallo acá no debe tumbar la
    respuesta al panel Admin — el guardado en Supabase ya es válido
    igual, el redeploy es un paso aparte.

    También es la señal común de "cambió el contenido" (todos los guardados y
    reindexaciones la llaman), así que acá se agenda la revisión automática de
    lo que estaba "por revisar": quizá la información nueva ya lo contesta."""
    revision_auto.programar()
    if not settings.VERCEL_DEPLOY_HOOK_URL:
        return
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(settings.VERCEL_DEPLOY_HOOK_URL)
            if resp.status_code not in (200, 201, 202):
                logger.warning(f"Deploy hook respondió HTTP {resp.status_code}: {resp.text}")
    except Exception as e:
        logger.warning(f"No se pudo disparar el redeploy de Vercel: {e}")


# ------------------------------------------------------------
# Propiedades
# ------------------------------------------------------------

@router.get("/admin/propiedades")
async def listar_propiedades(x_admin_key: str | None = Header(default=None)):
    _verificar_admin_key(x_admin_key)
    filas = await supabase_client.listar_propiedades_con_datos()
    return [
        {
            "id": f["id"], "nombre": f["nombre"], "zona": f.get("zona"),
            "actualizado_en": f.get("actualizado_en"),
            "avisos": completitud.evaluar_propiedad(f.get("datos") or {}),
        }
        for f in filas
    ]


@router.get("/admin/propiedades/{property_id}")
async def obtener_propiedad(property_id: str, x_admin_key: str | None = Header(default=None)):
    _verificar_admin_key(x_admin_key)
    datos = await supabase_client.obtener_property(property_id)
    if datos is None:
        raise HTTPException(status_code=404, detail="Propiedad no encontrada.")
    return datos


@router.post("/admin/propiedades")
async def guardar_propiedad(prop: dict, x_admin_key: str | None = Header(default=None)):
    _verificar_admin_key(x_admin_key)
    if not prop.get("id") or not prop.get("name"):
        raise HTTPException(status_code=400, detail="La propiedad necesita al menos 'id' y 'name'.")
    try:
        await property_service.guardar_y_reindexar_property(prop)
    except Exception as e:
        logger.error(f"Error guardando propiedad {prop.get('id')}: {e}")
        raise HTTPException(status_code=500, detail=f"No se pudo guardar: {e}")
    await _disparar_redeploy_sitio()
    return {"ok": True}


@router.delete("/admin/propiedades/{property_id}")
async def eliminar_propiedad(property_id: str, x_admin_key: str | None = Header(default=None)):
    _verificar_admin_key(x_admin_key)
    ok = await supabase_client.eliminar_property(property_id)
    if not ok:
        raise HTTPException(status_code=500, detail="No se pudo eliminar la propiedad.")
    await _disparar_redeploy_sitio()
    return {"ok": True}


# ------------------------------------------------------------
# Campos personalizados
# ------------------------------------------------------------

@router.get("/admin/campos")
async def listar_campos(x_admin_key: str | None = Header(default=None)):
    _verificar_admin_key(x_admin_key)
    campos = await supabase_client.listar_campos_personalizados()
    # Los campos "vacio_xxxxxxxx" los crea el panel de Vacíos de información
    # al responder una pregunta; su etiqueta es solo el inicio del mensaje del
    # huésped. Se les agrega `descripcion` con la casa/unidad, la pregunta
    # completa y la respuesta guardada, para que se entienda qué es cada uno.
    if any(str(c.get("id", "")).startswith("vacio_") for c in campos):
        try:
            vacios = await supabase_client.listar_vacios_informacion(solo_abiertos=False)
        except Exception as e:
            logger.warning(f"No se pudieron traer los vacíos para describir los campos: {e}")
            vacios = []
        por_prefijo = {str(v["id"])[:8]: v for v in vacios}
        for c in campos:
            cid = str(c.get("id", ""))
            if not cid.startswith("vacio_"):
                continue
            v = por_prefijo.get(cid[len("vacio_"):])
            if v:
                c["descripcion"] = {
                    "propiedad": v.get("nombre_propiedad"),
                    "unidad": v.get("etiqueta_unidad"),
                    "pregunta": v.get("pregunta"),
                    "respuesta": v.get("respuesta"),
                    "veces": v.get("veces_detectado"),
                }
    return campos


# ------------------------------------------------------------
# Vacíos de información — preguntas que Sofía no pudo responder pero sí
# identificó de qué propiedad se trataba (ver factor_tiene_info en
# main.py). Se listan acá para que el equipo las responda una vez; la
# respuesta queda en la lista `vaciosResueltos` de la unidad/propiedad y se
# reindexa, así Sofía ya la tiene disponible la próxima vez.
# ------------------------------------------------------------

@router.get("/admin/vacios-informacion")
async def endpoint_listar_vacios_informacion(x_admin_key: str | None = Header(default=None)):
    _verificar_admin_key(x_admin_key)
    return await supabase_client.listar_vacios_informacion(solo_abiertos=True)


@router.post("/admin/vacios-informacion/{vacio_id}/responder")
async def responder_vacio_informacion(vacio_id: str, payload: dict, x_admin_key: str | None = Header(default=None)):
    _verificar_admin_key(x_admin_key)
    respuesta = (payload.get("respuesta") or "").strip()
    if not respuesta:
        raise HTTPException(status_code=400, detail="Falta 'respuesta'.")

    todos = await supabase_client.listar_vacios_informacion(solo_abiertos=False)
    vacio = next((v for v in todos if v["id"] == vacio_id), None)
    if not vacio:
        raise HTTPException(status_code=404, detail="Vacío de información no encontrado.")

    property_id = vacio.get("property_id")
    unit_id = vacio.get("unit_id")
    prop = await supabase_client.obtener_property(property_id)
    if not prop:
        raise HTTPException(status_code=404, detail="La propiedad de este vacío ya no existe.")

    # Se guarda dentro de la propia unidad (o de la propiedad si no se
    # identificó la unidad), en su lista `vaciosResueltos`, y NO como campo
    # personalizado: así queda en cada casa, visible al final de su página y
    # editable en su ficha, y no engorda la lista general de campos.
    destino = None
    if unit_id:
        destino = next((u for u in prop.get("units", []) or [] if u.get("id") == unit_id), None)
        if destino is None:
            raise HTTPException(status_code=404, detail="La unidad de este vacío ya no existe en la propiedad.")
    else:
        destino = prop
    lista = destino.setdefault("vaciosResueltos", [])
    entrada = {"id": f"vacio_{vacio_id[:8]}", "pregunta": vacio["pregunta"].strip(), "respuesta": respuesta}
    existente = next((x for x in lista if x.get("id") == entrada["id"]), None)
    if existente:
        existente.update(entrada)
    else:
        lista.append(entrada)

    try:
        await property_service.guardar_y_reindexar_property(prop)
    except Exception as e:
        logger.error(f"Error guardando respuesta de vacío {vacio_id}: {e}")
        raise HTTPException(status_code=500, detail=f"No se pudo guardar: {e}")

    await supabase_client.resolver_vacio_informacion(vacio_id, respuesta)
    await _disparar_redeploy_sitio()
    return {"ok": True}


@router.delete("/admin/vacios-informacion/{vacio_id}")
async def descartar_vacio_informacion(vacio_id: str, x_admin_key: str | None = Header(default=None)):
    """Descarta un vacío de información SIN responderlo — no crea campo
    personalizado ni reindexa nada, solo lo borra de la lista (para
    duplicados o preguntas que no ameritan guardarse)."""
    _verificar_admin_key(x_admin_key)
    ok = await supabase_client.descartar_vacio_informacion(vacio_id)
    if not ok:
        raise HTTPException(status_code=500, detail="No se pudo descartar el vacío de información.")
    return {"ok": True}


# ------------------------------------------------------------
# Información general (FAQs, mensajes frecuentes, contactos) — lo que no
# pertenece a una propiedad puntual. Antes solo se podía cambiar
# reimportando el JSON completo; esto permite editarla directo desde el
# panel, sin tocar el archivo a mano.
# ------------------------------------------------------------

@router.get("/admin/general")
async def obtener_general(x_admin_key: str | None = Header(default=None)):
    _verificar_admin_key(x_admin_key)
    general = await supabase_client.obtener_configuracion_general("general", {})
    return general or {}


@router.post("/admin/general")
async def guardar_general(payload: dict, x_admin_key: str | None = Header(default=None)):
    _verificar_admin_key(x_admin_key)
    check_in = await supabase_client.obtener_configuracion_general("checkInGeneral")
    check_out = await supabase_client.obtener_configuracion_general("checkOutGeneral")
    master_table = await supabase_client.obtener_configuracion_general("masterTable", [])
    # Reindexar_general guarda Y regenera los fragmentos de búsqueda del
    # bot (knowledge_chunks) — así un cambio acá se refleja también en lo
    # que Sofía puede encontrar, no solo en lo que se ve en el sitio.
    await property_service.reindexar_general({
        "checkInGeneral": check_in, "checkOutGeneral": check_out,
        "general": payload, "masterTable": master_table,
    })
    await _disparar_redeploy_sitio()
    return {"ok": True}


@router.post("/admin/campos")
async def crear_campo(campo: dict, x_admin_key: str | None = Header(default=None)):
    _verificar_admin_key(x_admin_key)
    field_id = (campo.get("id") or "").strip()
    etiqueta = (campo.get("etiqueta") or "").strip()
    nivel = campo.get("nivel", "propiedad")
    if nivel not in ("propiedad", "unidad"):
        nivel = "propiedad"
    if not field_id or not etiqueta:
        raise HTTPException(status_code=400, detail="El campo necesita 'id' y 'etiqueta'.")
    ok = await supabase_client.crear_campo_personalizado(field_id, etiqueta, campo.get("tipo", "texto"), nivel)
    if not ok:
        raise HTTPException(status_code=500, detail="No se pudo crear el campo.")
    return {"ok": True}


@router.delete("/admin/campos/{field_id}")
async def eliminar_campo(field_id: str, x_admin_key: str | None = Header(default=None)):
    _verificar_admin_key(x_admin_key)
    await supabase_client.eliminar_campo_personalizado(field_id)
    return {"ok": True}


# ------------------------------------------------------------
# Export estático — lo consume scripts/generar-propiedades.mjs en el
# build de Vercel (server-side, nunca desde el navegador del visitante)
# ------------------------------------------------------------

@router.get("/export/propiedades.json")
async def exportar_propiedades(x_admin_key: str | None = Header(default=None)):
    _verificar_admin_key(x_admin_key)
    datos = await supabase_client.obtener_todo_para_export()
    if not datos:
        raise HTTPException(status_code=500, detail="No se pudo exportar desde Supabase.")
    return datos


# ------------------------------------------------------------
# Importación masiva — carga un propiedades.json completo sin tocar
# una terminal. Corre en segundo plano (puede tardar varios minutos
# generando un embedding por fragmento) — el navegador solo dispara y
# consulta el progreso.
# ------------------------------------------------------------

async def _correr_importacion(datos: dict):
    total = 1 + len(datos.get("properties", []))  # +1 por la info general
    state.iniciar_importacion(total)
    try:
        await property_service.reindexar_general(datos)
        state.avanzar_importacion("Información general")
        for prop in datos.get("properties", []):
            await property_service.guardar_y_reindexar_property(prop, origen="importar")
            state.avanzar_importacion(prop.get("name", prop.get("id", "")))
        state.finalizar_importacion(error=None)
        await _disparar_redeploy_sitio()
    except Exception as e:
        logger.error(f"Error en importación masiva: {e}")
        state.finalizar_importacion(error=str(e))


@router.post("/admin/importar")
async def importar_propiedades(datos: dict, x_admin_key: str | None = Header(default=None)):
    _verificar_admin_key(x_admin_key)
    if state.obtener_estado_importacion()["corriendo"]:
        raise HTTPException(status_code=409, detail="Ya hay una importación en curso.")
    if not isinstance(datos.get("properties"), list) or not datos["properties"]:
        raise HTTPException(status_code=400, detail="El JSON no tiene un array 'properties' con datos.")
    asyncio.create_task(_correr_importacion(datos))
    return {"ok": True, "mensaje": "Importación iniciada en segundo plano."}


async def _correr_reindexacion(filas: list[dict]):
    """Regenera los fragmentos de búsqueda de cada propiedad a partir de lo
    que YA está en Supabase (no importa ningún JSON). Sirve cuando los datos
    se corrigieron directo en la base y Sofía todavía responde con el viejo."""
    state.iniciar_importacion(len(filas))
    try:
        for fila in filas:
            prop = fila.get("datos") or {}
            if not prop.get("id") or not prop.get("name"):
                logger.warning(f"Reindexación: se omite {fila.get('id')} (datos sin id o name).")
                state.avanzar_importacion(fila.get("nombre") or fila.get("id") or "")
                continue
            await property_service.guardar_y_reindexar_property(prop, origen="reindexar")
            state.avanzar_importacion(prop.get("name", prop.get("id", "")))
        state.finalizar_importacion(error=None)
        await _disparar_redeploy_sitio()
    except Exception as e:
        logger.error(f"Error en reindexación: {e}")
        state.finalizar_importacion(error=str(e))


@router.post("/admin/reindexar")
async def reindexar_propiedades(x_admin_key: str | None = Header(default=None)):
    """Reindexa TODAS las propiedades desde lo que hay en Supabase. Usa el
    mismo indicador de progreso que /admin/importar (consultar
    /admin/importar/estado)."""
    _verificar_admin_key(x_admin_key)
    if state.obtener_estado_importacion()["corriendo"]:
        raise HTTPException(status_code=409, detail="Ya hay una importación o reindexación en curso.")
    filas = await supabase_client.listar_propiedades_con_datos()
    if not filas:
        raise HTTPException(status_code=500, detail="No se pudieron leer las propiedades de Supabase.")
    asyncio.create_task(_correr_reindexacion(filas))
    return {"ok": True, "total": len(filas), "mensaje": "Reindexación iniciada en segundo plano."}


def _rango_a_fechas(rango: str) -> tuple[datetime, datetime, str]:
    """Traduce el filtro de período del Dashboard en vivo (mes actual /
    3 meses / semestral / año) a un rango [desde, hasta) concreto. El
    mes en curso siempre queda parcial (llega hasta "ahora"), igual que
    ya pasaba con el informe de un mes puntual."""
    ahora = datetime.now(timezone.utc)
    primer_dia_mes_actual = datetime(ahora.year, ahora.month, 1, tzinfo=timezone.utc)

    def _restar_meses(fecha: datetime, meses: int) -> datetime:
        mes_total = fecha.month - 1 - meses
        anio = fecha.year + mes_total // 12
        mes = mes_total % 12 + 1
        return datetime(anio, mes, 1, tzinfo=timezone.utc)

    if rango == "actual":
        return primer_dia_mes_actual, ahora, "Mes actual"
    if rango == "3m":
        return _restar_meses(primer_dia_mes_actual, 2), ahora, "Últimos 3 meses"
    if rango == "6m":
        return _restar_meses(primer_dia_mes_actual, 5), ahora, "Últimos 6 meses (semestral)"
    if rango == "anio":
        return datetime(ahora.year, 1, 1, tzinfo=timezone.utc), ahora, f"Año {ahora.year}"
    raise HTTPException(status_code=400, detail="rango debe ser: actual, 3m, 6m o anio")


@router.get("/admin/informe-mensual")
async def informe_mensual(
    anio: int | None = None, mes: int | None = None, rango: str | None = None,
    x_admin_key: str | None = Header(default=None),
):
    _verificar_admin_key(x_admin_key)
    if rango:
        desde_dt, hasta_dt, etiqueta = _rango_a_fechas(rango)
        informe = await supabase_client.generar_informe_periodo(desde_dt, hasta_dt, etiqueta)
    else:
        if anio is None or mes is None:
            raise HTTPException(status_code=400, detail="Especificá 'anio' y 'mes', o 'rango'.")
        if not (1 <= mes <= 12):
            raise HTTPException(status_code=400, detail="mes debe estar entre 1 y 12")
        informe = await supabase_client.generar_informe_mensual(anio, mes)
    # Si hay consultas que nunca se revisaron contra la información actual, se
    # revisan en segundo plano; la próxima vez que se abra el Dashboard ya salen filtradas.
    if (informe.get("revision_auto") or {}).get("sin_revisar"):
        revision_auto.programar(2)
    return informe


NOMBRES_MES = [
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
]


def _seccion_indice_servicio(datos: dict | None, etiqueta_celda: str, estilo_celda: str, estilo_header: str, estilo_tabla: str) -> str:
    if not datos or datos.get("pct") is None:
        return "<p style='color:#94a3b8;font-size:13px;'>Sin reportes este mes.</p>"
    fondos_semaforo = {"verde": "#10261c", "amarillo": "#2a2311", "rojo": "#2a1414"}
    letras_semaforo = {"verde": "#4ade80", "amarillo": "#fbbf24", "rojo": "#f87171"}
    filas_unidad = "".join(
        f"<tr><td style='{estilo_celda}'>{u['unidad']}</td>"
        f"<td style='{estilo_celda};background:{fondos_semaforo.get(u['color'], '#131c2e')};"
        f"color:{letras_semaforo.get(u['color'], '#e5eaf3')};font-weight:600;'>{u['pct']}% ({u['resueltos_primera_vez']} de {u['total_reportes']})</td></tr>"
        for u in datos["por_unidad"]
    )
    return f"""
    <p style="font-size:14px;">
      <strong>{datos['pct']}%</strong> de los reportes ({datos['resueltos_primera_vez']} de {datos['total_reportes']})
      no necesitaron un reporte de seguimiento del mismo tipo, en la misma unidad, dentro de los 7 días
      siguientes.
    </p>
    <table style="{estilo_tabla}">
      <tr><th style="{estilo_header}">Unidad</th><th style="{estilo_header}">{etiqueta_celda}</th></tr>
      {filas_unidad or f"<tr><td style='{estilo_celda}' colspan='2'>—</td></tr>"}
    </table>
    <p style="color:#94a3b8;font-size:12px;">
      Nota: es una aproximación (basada en el estándar internacional "First Contact Resolution") — todavía no
      hay un botón para marcar un reporte como resuelto, así que no es una medición exacta.
    </p>
    """


def _formatear_informe_html(informe: dict) -> str:
    total = informe["total_consultas"]
    nombre_mes = NOMBRES_MES[informe["mes"] - 1]
    titulo_periodo = informe.get("periodo_etiqueta") or f"{nombre_mes.capitalize()} {informe['anio']}"

    def _fecha_legible(iso: str | None) -> str:
        if not iso:
            return "—"
        try:
            d = datetime.strptime(iso[:10], "%Y-%m-%d")
            return d.strftime("%d/%m/%Y")
        except ValueError:
            return iso

    rango_fechas = f"{_fecha_legible(informe.get('periodo_desde'))} – {_fecha_legible(informe.get('periodo_hasta'))}"

    # Resumen ejecutivo — los números que más le importan al encargado,
    # arriba de todo, antes de entrar al detalle.
    pct_confianza_alta = round(informe["por_confianza"].get("alta", 0) / total * 100) if total else 0
    pct_sentimiento_negativo = round(informe["por_sentimiento"].get("negativo", 0) / total * 100) if total else 0
    indices_servicio = informe.get("indices_servicio") or {}
    pct_limpieza = (indices_servicio.get("limpieza") or {}).get("pct")
    pct_mantenimiento = (indices_servicio.get("mantenimiento") or {}).get("pct")
    texto_limpieza = f"{pct_limpieza}%" if pct_limpieza is not None else "—"
    texto_mantenimiento = f"{pct_mantenimiento}%" if pct_mantenimiento is not None else "—"

    def _filas(d: dict) -> str:
        if not d:
            return f"<tr><td style='{estilo_celda}' colspan='3'>—</td></tr>"
        filas_ordenadas = sorted(d.items(), key=lambda kv: kv[1], reverse=True)
        return "".join(
            f"<tr><td style='{estilo_celda}'>{k}</td><td style='{estilo_celda}'>{v}</td>"
            f"<td style='{estilo_celda}'>{round(v / total * 100) if total else 0}%</td></tr>"
            for k, v in filas_ordenadas
        )

    # Preferir los campos por unidad (más detallados); si viniera de una
    # versión vieja del backend sin estos campos, usar los de propiedad.
    por_unidad = informe.get("por_unidad") or informe.get("por_propiedad") or {}
    confianza_baja_por_unidad = informe.get("confianza_baja_por_unidad") or informe.get("confianza_baja_por_propiedad") or {}
    sentimiento_negativo_por_unidad = informe.get("sentimiento_negativo_por_unidad") or informe.get("sentimiento_negativo_por_propiedad") or {}

    def _etiqueta_corta(etiqueta: str) -> str:
        """Para el eje del gráfico de barras — la etiqueta completa es
        'Propiedad — Número — Nombre de Airbnb'; para el gráfico alcanza
        con 'Propiedad — Número', sin el nombre de Airbnb que puede ser
        largo y amontonar el eje."""
        partes = etiqueta.split(" — ")
        return " — ".join(partes[:2]) if len(partes) > 2 else etiqueta

    def _filas_unidad() -> str:
        filas = ""
        for u, tipos in por_unidad.items():
            resumen = ", ".join(f"{t}: {n}" for t, n in sorted(tipos.items(), key=lambda kv: kv[1], reverse=True))
            filas += f"<tr><td style='{estilo_celda}'>{u}</td><td style='{estilo_celda}'>{resumen}</td></tr>"
        return filas or f"<tr><td style='{estilo_celda}' colspan='2'>—</td></tr>"

    def _filas_conteo_unidad(d: dict) -> str:
        if not d:
            return f"<tr><td style='{estilo_celda}' colspan='2'>Ninguna — todo en orden</td></tr>"
        filas_ordenadas = sorted(d.items(), key=lambda kv: kv[1], reverse=True)
        return "".join(
            f"<tr><td style='{estilo_celda}'>{u}</td><td style='{estilo_celda}'>{n}</td></tr>"
            for u, n in filas_ordenadas
        )

    def _lista_ejemplos(ejemplos: list, mostrar_confianza: bool = False) -> str:
        if not ejemplos:
            return "<p style='color:#94a3b8;font-size:13px;'>Ninguno en este período.</p>"
        etiquetas_confianza = {
            "media": f"<span style='color:{graficos_informe.COLOR_CONFIANZA['media']};'>●</span> Media",
            "baja": f"<span style='color:{graficos_informe.COLOR_CONFIANZA['baja']};'>●</span> Baja",
        }
        items = "".join(
            f"<li style='margin-bottom:10px;'>"
            f"<strong style='color:{TEXTO_CLARO};'>{e['propiedad']}</strong>"
            + (f" · {etiquetas_confianza.get(e.get('confianza'), e.get('confianza'))}" if mostrar_confianza and e.get("confianza") else "")
            + f" <span style='color:{TEXTO_TENUE};'>· {e.get('tipo', '')} · {e.get('fecha', '')}</span><br/>"
            f"<span style='color:{TEXTO_TENUE};'>{e['mensaje']}</span></li>"
            for e in ejemplos
        )
        return f"<ul style='font-size:13px;padding-left:18px;'>{items}</ul>"

    def _celda_color(color: str, texto: str) -> str:
        fondos = {"verde": "#10261c", "amarillo": "#2a2311", "rojo": "#2a1414"}
        letras = {"verde": "#4ade80", "amarillo": "#fbbf24", "rojo": "#f87171"}
        return (
            f"<td style='{estilo_celda}background:{fondos.get(color, FONDO_TARJETA)};"
            f"color:{letras.get(color, TEXTO_CLARO)};font-weight:600;'>{texto}</td>"
        )

    def _filas_rendimiento_unidad() -> str:
        filas_r = informe.get("rendimiento_por_unidad") or []
        if not filas_r:
            return "<tr><td colspan='3'>—</td></tr>"
        partes = []
        for r in filas_r:
            fila = f"<tr><td style='{estilo_celda}'>{r['unidad']} ({r['total_consultas']} consultas)</td>"
            fila += _celda_color(r["confianza_color"], f"{r['confianza_pct']}% confianza alta")
            fila += _celda_color(r["sentimiento_color"], f"{r['sentimiento_pct']}% sin sentimiento negativo")
            fila += "</tr>"
            partes.append(fila)
        return "".join(partes)

    def _tarjeta_kpi(valor: str, etiqueta: str, color: str) -> str:
        return f"""
        <td style="width:50%;padding:6px;">
          <div style="border:1px solid {BORDE};border-radius:8px;padding:14px 16px;background:{FONDO_TARJETA};">
            <p style="font-size:26px;font-weight:800;color:{color};margin:0;">{valor}</p>
            <p style="font-size:11px;color:{TEXTO_TENUE};margin:4px 0 0 0;text-transform:uppercase;letter-spacing:0.5px;">{etiqueta}</p>
          </div>
        </td>
        """

    # Mismo tema oscuro navy del Dashboard en vivo (App.jsx) — las
    # constantes de color viven en graficos_informe.py para que el HTML
    # y los gráficos matplotlib usen EXACTAMENTE los mismos hex.
    FONDO_PAGINA = "#0b1220"
    FONDO_TARJETA = graficos_informe.FONDO_TARJETA
    BORDE = graficos_informe.BORDE_TARJETA
    TEXTO_CLARO = graficos_informe.TEXTO_CLARO
    TEXTO_TENUE = graficos_informe.TEXTO_TENUE
    COLOR_ACENTO = graficos_informe.COLOR_ACENTO
    estilo_marca_bg = "#1e3a8a"

    # OJO: "background" no se hereda en CSS — sin ponerlo explícito en
    # cada <td>, xhtml2pdf los pinta blancos por default (aunque el
    # contenedor sea oscuro), quedando el texto claro ilegible.
    estilo_tabla = "border-collapse:collapse;width:100%;margin-bottom:24px;"
    estilo_celda = f"border:1px solid {BORDE};padding:8px 12px;text-align:left;font-size:14px;color:{TEXTO_CLARO};background:{FONDO_TARJETA};"
    estilo_header = estilo_celda + f"background:#0f1b33;font-weight:600;"

    def _img(b64: str, ancho: int = 380) -> str:
        if not b64:
            return ""
        return f'<img src="data:image/png;base64,{b64}" width="{ancho}" style="display:block;margin:8px 0 16px 0;" />'

    def _titulo_seccion(texto: str, color_dot: str = "#e1543c") -> str:
        # Mismo estilo que los encabezados de sección del Dashboard en vivo
        # (punto de color + mayúsculas) — para que se sienta la misma
        # jerarquía visual, no un informe corporativo aparte.
        return (
            f"<p style='font-size:12px;font-weight:700;letter-spacing:1px;color:{TEXTO_TENUE};"
            f"margin:28px 0 10px 0;text-transform:uppercase;'>"
            f"<span style='color:{color_dot};'>●</span> {texto}</p>"
        )

    def _tarjeta_donut(titulo: str, imagen: str, datos: dict, colores: dict | None = None) -> str:
        total_d = sum(datos.values()) or 1
        filas_ordenadas = sorted(datos.items(), key=lambda kv: kv[1], reverse=True)
        filas_html = "".join(
            f"<tr>"
            f"<td style='padding:3px 0;font-size:11.5px;color:{TEXTO_CLARO};'>"
            f"<span style='color:{(colores or {}).get(k) or graficos_informe.PALETA[i % len(graficos_informe.PALETA)]};'>●</span> {str(k).capitalize()}</td>"
            f"<td style='padding:3px 0;font-size:11.5px;color:{TEXTO_TENUE};text-align:right;'>{v} · {round(v / total_d * 100)}%</td>"
            f"</tr>"
            for i, (k, v) in enumerate(filas_ordenadas)
        )
        return f"""
        <td style="width:33.3%;padding:5px;vertical-align:top;">
          <div style="border:1px solid {BORDE};border-radius:8px;padding:12px;background:{FONDO_TARJETA};">
            <p style="font-size:13px;font-weight:700;color:{TEXTO_CLARO};margin:0 0 4px 0;">{titulo}</p>
            {imagen}
            <table style="width:100%;border-collapse:collapse;">{filas_html}</table>
          </div>
        </td>
        """

    def _tarjeta_grafico(titulo: str, subtitulo: str, imagenes: str) -> str:
        return f"""
        <td style="width:50%;padding:5px;vertical-align:top;">
          <div style="border:1px solid {BORDE};border-radius:8px;padding:12px;background:{FONDO_TARJETA};">
            <p style="font-size:13px;font-weight:700;color:{TEXTO_CLARO};margin:0 0 4px 0;">{titulo}</p>
            {f"<p style='font-size:11px;color:{TEXTO_TENUE};margin:0 0 6px 0;'>{subtitulo}</p>" if subtitulo else ""}
            {imagenes}
          </div>
        </td>
        """

    # xhtml2pdf/reportlab no pinta el fondo de la página con
    # "@page { background-color }" ni con "html, body { background }"
    # (probado — no tiene efecto), pero SÍ soporta "@page { background-image }".
    # Usamos una imagen sólida navy del tamaño de la hoja carta para que TODA
    # la hoja —incluido el margen— salga navy, igual que el Dashboard.
    fondo_pagina_b64 = graficos_informe.imagen_solida(FONDO_PAGINA, ancho=850, alto=1100)

    img_tipo = _img(graficos_informe.grafico_circular(informe["por_tipo"], "Consultas por tipo"), 190)
    img_sentimiento = _img(graficos_informe.grafico_circular(
        informe["por_sentimiento"], "Consultas por sentimiento", graficos_informe.COLOR_SENTIMIENTO,
    ), 190)
    img_confianza = _img(graficos_informe.grafico_circular(
        informe["por_confianza"], "Confianza de las respuestas", graficos_informe.COLOR_CONFIANZA,
    ), 190)
    por_unidad_corto = {_etiqueta_corta(u): tipos for u, tipos in por_unidad.items()}
    img_volumen = _img(graficos_informe.grafico_barras_volumen(por_unidad_corto, "Consultas por unidad"), 280)
    rendimiento_corto = [{**r, "unidad": _etiqueta_corta(r["unidad"])} for r in (informe.get("rendimiento_por_unidad") or [])]
    img_confianza_unidad = _img(graficos_informe.grafico_barras_semaforo(
        rendimiento_corto, "confianza_pct", "confianza_color",
        "% de respuestas de confianza alta, por unidad", "% confianza alta",
    ), 280)
    img_sentimiento_unidad = _img(graficos_informe.grafico_barras_semaforo(
        rendimiento_corto, "sentimiento_pct", "sentimiento_color",
        "% sin sentimiento negativo, por unidad", "% sin sentimiento negativo",
    ), 280)

    def _seccion(html_interno: str) -> str:
        return f'<div style="page-break-inside:avoid;">{html_interno}</div>'

    return f"""
    <style>
      @page {{
        size: letter; margin: 1.5cm;
        background-image: url("data:image/png;base64,{fondo_pagina_b64}");
        background-repeat: no-repeat;
      }}
      html, body {{ background: {FONDO_PAGINA}; }}
      table {{ page-break-inside: avoid; }}
      h3 {{ page-break-after: avoid; }}
    </style>
    <div style="font-family:sans-serif;color:{TEXTO_CLARO};background:{FONDO_PAGINA};width:100%;padding:14px;">

      <table style="width:100%;border-collapse:collapse;margin-bottom:24px;">
        <tr>
          <td style="background:{estilo_marca_bg};padding:18px 24px;border-radius:8px 0 0 8px;width:66%;vertical-align:top;">
            <div style="color:#93c5fd;font-size:10.5px;letter-spacing:0.5px;margin:0;line-height:1.4;">S.O.F.I.A. — Sistema Operativo de Fidelización e Información Avanzada</div>
            <div style="color:white;font-size:21px;font-weight:700;margin:6px 0 0 0;line-height:1.3;">Informe de atención al huésped</div>
            <div style="color:#dbeafe;font-size:12.5px;margin:8px 0 0 0;line-height:1.3;">{titulo_periodo} · {rango_fechas}</div>
            <div style="color:#93c5fd;font-size:10.5px;margin:4px 0 0 0;line-height:1.3;">Cliente: Zafiro Property Management</div>
          </td>
          <td style="background:{COLOR_ACENTO};padding:18px;border-radius:0 8px 8px 0;width:34%;text-align:center;vertical-align:middle;">
            <div style="color:white;font-size:32px;font-weight:800;line-height:1.1;">{total}</div>
            <div style="color:#ffe4d6;font-size:10.5px;text-transform:uppercase;letter-spacing:0.5px;margin-top:2px;">consultas atendidas</div>
          </td>
        </tr>
      </table>

      <p style="font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:1px;color:{TEXTO_TENUE};margin-bottom:10px;">Resumen ejecutivo</p>
      <table style="width:100%;border-collapse:collapse;margin-bottom:28px;">
        <tr>
          {_tarjeta_kpi(str(total), "Consultas totales", "#1e3a8a")}
          {_tarjeta_kpi(f"{pct_confianza_alta}%", "Confianza alta", "#16a34a" if pct_confianza_alta >= 70 else "#d97706" if pct_confianza_alta >= 40 else "#dc2626")}
        </tr>
        <tr>
          {_tarjeta_kpi(f"{pct_sentimiento_negativo}%", "Sentimiento negativo", "#dc2626" if pct_sentimiento_negativo >= 20 else "#d97706" if pct_sentimiento_negativo >= 10 else "#16a34a")}
          {_tarjeta_kpi(texto_limpieza, "Índice de limpieza", "#16a34a" if (pct_limpieza or 0) >= 70 else "#d97706" if (pct_limpieza or 0) >= 40 else "#dc2626")}
        </tr>
        <tr>
          {_tarjeta_kpi(texto_mantenimiento, "Índice de mantenimiento", "#16a34a" if (pct_mantenimiento or 0) >= 70 else "#d97706" if (pct_mantenimiento or 0) >= 40 else "#dc2626")}
          <td style="width:50%;"></td>
        </tr>
      </table>

      {_titulo_seccion("Por tipo, sentimiento y confianza")}
      {_seccion(f'''
      <table style="width:100%;border-collapse:collapse;">
        <tr>
          {_tarjeta_donut("Consultas por tipo", img_tipo, informe["por_tipo"])}
          {_tarjeta_donut("Consultas por sentimiento", img_sentimiento, informe["por_sentimiento"], graficos_informe.COLOR_SENTIMIENTO)}
          {_tarjeta_donut("Confianza de respuestas", img_confianza, informe["por_confianza"], graficos_informe.COLOR_CONFIANZA)}
        </tr>
      </table>
      ''')}

      <table style="{estilo_tabla}margin-top:16px;">
        <tr><th style="{estilo_header}">Tipo</th><th style="{estilo_header}">Cantidad</th><th style="{estilo_header}">%</th></tr>
        {_filas(informe['por_tipo'])}
      </table>

      {_titulo_seccion("Por unidad")}
      {_seccion(f'''
      <table style="width:100%;border-collapse:collapse;">
        <tr>
          {_tarjeta_grafico("Consultas por unidad", "", img_volumen)}
          {_tarjeta_grafico(
              "Rendimiento del bot por unidad",
              "Verde = va bien · amarillo = revisar · rojo = necesita atención",
              img_confianza_unidad + img_sentimiento_unidad,
          )}
        </tr>
      </table>
      ''')}

      <table style="{estilo_tabla}margin-top:16px;">
        <tr><th style="{estilo_header}">Unidad</th><th style="{estilo_header}">Desglose</th></tr>
        {_filas_unidad()}
      </table>

      <p style="font-size:13px;font-weight:600;color:{TEXTO_CLARO};margin:20px 0 6px 0;">Detalle de rendimiento por unidad</p>
      <table style="{estilo_tabla}">
        <tr>
          <th style="{estilo_header}">Unidad</th>
          <th style="{estilo_header}">Confianza</th>
          <th style="{estilo_header}">Sentimiento</th>
        </tr>
        {_filas_rendimiento_unidad()}
      </table>

      {_titulo_seccion("Índices de servicio")}
      {_seccion(f'''
      <h3>Índice de limpieza</h3>
      {_seccion_indice_servicio(indices_servicio.get("limpieza"), "Índice", estilo_celda, estilo_header, estilo_tabla)}
      ''')}

      {_seccion(f'''
      <h3>Índice de mantenimiento</h3>
      {_seccion_indice_servicio(indices_servicio.get("mantenimiento"), "Índice", estilo_celda, estilo_header, estilo_tabla)}
      ''')}

      {_seccion(f'''
      <h3><span style="color:#d97706;">●</span> Unidades con más respuestas de baja confianza</h3>
      <p style="color:#94a3b8;font-size:12px;">Señal directa de dónde completar más datos — cruzalo con los avisos de la lista de propiedades en Admin.</p>
      <table style="{estilo_tabla}">
        <tr><th style="{estilo_header}">Unidad</th><th style="{estilo_header}">Respuestas de baja confianza</th></tr>
        {_filas_conteo_unidad(confianza_baja_por_unidad)}
      </table>
      ''')}

      {_seccion(f'''
      <h3><span style="color:#dc2626;">●</span> Unidades con más sentimiento negativo</h3>
      <table style="{estilo_tabla}">
        <tr><th style="{estilo_header}">Unidad</th><th style="{estilo_header}">Consultas con sentimiento negativo</th></tr>
        {_filas_conteo_unidad(sentimiento_negativo_por_unidad)}
      </table>
      ''')}

      {_seccion(f'''
      <h3><span style="color:#d97706;">●</span><span style="color:#dc2626;">●</span> Por revisar — confianza media o baja</h3>
      <p style="color:#94a3b8;font-size:12px;">Contexto real de la pregunta para poder revisar la conversación y ver si falta completar información en esa unidad.
      {f"Ya se quitaron {informe['revision_auto']['resueltas']} que la información actual contesta." if (informe.get('revision_auto') or {}).get('resueltas') else ""}</p>
      {_lista_ejemplos(informe.get('ejemplos_por_revisar', []), mostrar_confianza=True)}
      ''')}

      {_seccion(f'''
      <h3><span style="color:#dc2626;">●</span> Por revisar — sentimiento negativo</h3>
      {_lista_ejemplos(informe.get('ejemplos_sentimiento_negativo', []))}
      ''')}

      <div style="border-top:1px solid {BORDE};margin-top:16px;padding-top:12px;">
        <p style="color:#94a3b8;font-size:11px;margin:0;">
          Generado automáticamente por S.O.F.I.A. el {datetime.now(timezone.utc).strftime('%d/%m/%Y')}. Documento
          confidencial — uso interno de Zafiro Property Management.
        </p>
      </div>
    </div>
    """


@router.get("/admin/informe-mensual/pdf")
async def informe_mensual_pdf(
    anio: int | None = None, mes: int | None = None, rango: str | None = None,
    x_admin_key: str | None = Header(default=None),
):
    _verificar_admin_key(x_admin_key)

    from io import BytesIO
    from xhtml2pdf import pisa

    if rango:
        desde_dt, hasta_dt, etiqueta = _rango_a_fechas(rango)
        informe = await supabase_client.generar_informe_periodo(desde_dt, hasta_dt, etiqueta)
        nombre_archivo = f"informe_{rango}_{hasta_dt.date().isoformat()}.pdf"
    else:
        if anio is None or mes is None:
            raise HTTPException(status_code=400, detail="Especificá 'anio' y 'mes', o 'rango'.")
        if not (1 <= mes <= 12):
            raise HTTPException(status_code=400, detail="mes debe estar entre 1 y 12")
        informe = await supabase_client.generar_informe_mensual(anio, mes)
        nombre_archivo = f"informe_{anio}-{mes:02d}.pdf"

    html = _formatear_informe_html(informe)

    buffer = BytesIO()
    resultado = pisa.CreatePDF(html, dest=buffer)
    if resultado.err:
        raise HTTPException(status_code=500, detail="No se pudo generar el PDF del informe.")

    return Response(
        content=buffer.getvalue(),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{nombre_archivo}"'},
    )


@router.post("/admin/informe-mensual/enviar")
async def enviar_informe_mensual(
    anio: int | None = None, mes: int | None = None, x_admin_key: str | None = Header(default=None)
):
    _verificar_admin_key(x_admin_key)

    if anio is None or mes is None:
        # Sin especificar, se manda el MES ANTERIOR (el que ya cerró) —
        # tiene sentido como default para un envío mensual de cierre.
        hoy = datetime.now(timezone.utc)
        primer_dia_mes_actual = hoy.replace(day=1)
        mes_pasado = primer_dia_mes_actual - timedelta(days=1)
        anio, mes = mes_pasado.year, mes_pasado.month

    destinatarios_raw = await supabase_client.obtener_config("informe_mensual_destinatarios")
    destinatarios = [d.strip() for d in (destinatarios_raw or "").split(",") if d.strip()]
    if not destinatarios:
        raise HTTPException(
            status_code=400,
            detail="No hay destinatarios configurados — agregalos en Admin → Configuración general.",
        )

    informe = await supabase_client.generar_informe_mensual(anio, mes)
    html = _formatear_informe_html(informe)
    asunto = f"Informe mensual Zafiro — {NOMBRES_MES[mes - 1].capitalize()} {anio}"

    ok = await email_client.enviar_email(destinatarios, asunto, html)
    if not ok:
        raise HTTPException(
            status_code=500,
            detail="No se pudo enviar el correo — revisá RESEND_API_KEY en Railway.",
        )
    return {"ok": True, "enviado_a": destinatarios, "anio": anio, "mes": mes}


@router.get("/admin/importar/estado")
async def estado_importacion(x_admin_key: str | None = Header(default=None)):
    _verificar_admin_key(x_admin_key)
    return state.obtener_estado_importacion()


# ------------------------------------------------------------
# Lugares cercanos (aeropuertos, parques, playas, hospitales, restaurantes).
# Importar guarda el catálogo + los pines y recalcula `cercanias` de cada
# propiedad; recalcular repite solo el cálculo con el catálogo guardado
# (por si se corrigió un pin). Corre en segundo plano: regenera
# fragmentos con embeddings y puede tardar un par de minutos.
# ------------------------------------------------------------

async def _correr_recalculo_cercanias():
    cercanias.ESTADO.update(corriendo=True, mensaje="Recalculando cercanías…", resumen=None, error=None)
    try:
        resumen = await cercanias.recalcular_todas()
        cercanias.ESTADO.update(corriendo=False, mensaje="Listo", resumen=resumen)
        await _disparar_redeploy_sitio()
    except Exception as e:
        logger.error(f"Error recalculando cercanías: {e}")
        cercanias.ESTADO.update(corriendo=False, mensaje="Falló", error=str(e))


@router.post("/admin/lugares/importar")
async def importar_lugares(catalogo: dict, x_admin_key: str | None = Header(default=None)):
    _verificar_admin_key(x_admin_key)
    if cercanias.ESTADO["corriendo"]:
        raise HTTPException(status_code=409, detail="Ya hay un recálculo de cercanías en curso.")
    guardado, errores = await cercanias.guardar_catalogo(catalogo)
    if errores:
        raise HTTPException(status_code=400, detail={"mensaje": "Catálogo inválido; no se guardó nada.", "errores": errores[:20]})
    asyncio.create_task(_correr_recalculo_cercanias())
    return {"ok": True, "lugares": len(guardado["lugares"]), "pines": len(guardado["pines"]),
            "mensaje": "Catálogo guardado; recalculando cercanías en segundo plano."}


@router.post("/admin/lugares/recalcular")
async def recalcular_lugares(x_admin_key: str | None = Header(default=None)):
    _verificar_admin_key(x_admin_key)
    if cercanias.ESTADO["corriendo"]:
        raise HTTPException(status_code=409, detail="Ya hay un recálculo de cercanías en curso.")
    cat = await cercanias.obtener_catalogo_guardado()
    if not cat.get("lugares"):
        raise HTTPException(status_code=400, detail="No hay catálogo guardado; usá /admin/lugares/importar primero.")
    asyncio.create_task(_correr_recalculo_cercanias())
    return {"ok": True, "mensaje": "Recalculando cercanías en segundo plano."}


@router.get("/admin/lugares/estado")
async def estado_lugares(x_admin_key: str | None = Header(default=None)):
    _verificar_admin_key(x_admin_key)
    cat = await cercanias.obtener_catalogo_guardado()
    return {**cercanias.ESTADO, "lugares": len(cat.get("lugares") or []), "pines": len(cat.get("pines") or {}), "fecha": cat.get("fecha")}


@router.post("/admin/airbnb/completar-vacios")
async def completar_vacios_airbnb(payload: dict | None = None, x_admin_key: str | None = Header(default=None)):
    """Lee los anuncios de Airbnb y completa SOLO los campos vacíos de la app
    (reglas de la casa, seguridad, cómo llegar). Con {"aplicar": false} (por
    defecto) solo informa qué agregaría; con {"aplicar": true} guarda."""
    _verificar_admin_key(x_admin_key)
    aplicar = bool((payload or {}).get("aplicar"))
    try:
        resultado = await airbnb_vacios.completar_vacios(aplicar)
    except Exception as e:
        logger.error(f"Error completando vacíos desde Airbnb: {e}")
        raise HTTPException(status_code=500, detail=f"No se pudo completar desde Airbnb: {e}")
    if aplicar and resultado["guardadas"]:
        await _disparar_redeploy_sitio()
    return resultado


# ------------------------------------------------------------
# Configuración general editable desde el panel — hoy: los números de
# WhatsApp de los coordinadores de mantenimiento/limpieza. Guardado en
# Supabase (configuracion_general), con las variables de entorno de
# Railway como respaldo si todavía no se configuró nada acá.
# ------------------------------------------------------------

CLAVES_CONFIG_EDITABLE = ["whatsapp_mantenimiento_default", "whatsapp_limpieza_default", "informe_mensual_destinatarios"]


@router.get("/admin/configuracion")
async def obtener_configuracion(x_admin_key: str | None = Header(default=None)):
    _verificar_admin_key(x_admin_key)
    resultado = {}
    for clave in CLAVES_CONFIG_EDITABLE:
        resultado[clave] = await supabase_client.obtener_config(clave)
    return resultado


@router.post("/admin/configuracion")
async def guardar_configuracion(payload: dict, x_admin_key: str | None = Header(default=None)):
    _verificar_admin_key(x_admin_key)
    for clave in CLAVES_CONFIG_EDITABLE:
        if clave in payload:
            await supabase_client.upsert_configuracion_general(clave, payload[clave])
    return {"ok": True}


# ------------------------------------------------------------
# Guía pública externa (guia.zafiropm.com) — previsualizar (con
# comparación si la propiedad ya existe) y aplicar solo los cambios
# que el admin eligió a mano. Nunca escribe nada en el primer paso.
# ------------------------------------------------------------

@router.post("/admin/previsualizar-guia")
async def previsualizar_guia(payload: dict, x_admin_key: str | None = Header(default=None)):
    _verificar_admin_key(x_admin_key)
    url = (payload.get("url") or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="Falta 'url'.")

    try:
        html = await fuente_externa.obtener_html(url)
        guia = fuente_externa.parsear_guia_zafiropm(html)
    except Exception as e:
        logger.error(f"Error leyendo guía externa ({url}): {e}")
        raise HTTPException(status_code=502, detail=f"No se pudo leer la guía externa: {e}")

    property_id = (payload.get("property_id") or "").strip() or None
    comparacion = None
    campos_prellenado = None

    if property_id:
        prop_actual = await supabase_client.obtener_property(property_id)
        if prop_actual:
            comparacion = fuente_externa.comparar_con_actual(guia, prop_actual)
            # Guarda también una copia de referencia — informativo, no pisa lo curado.
            await supabase_client.guardar_guia_externa(property_id, guia)
    else:
        campos_prellenado = fuente_externa.mapear_a_property_nueva(
            guia, payload.get("id_sugerido", "") or "", url
        )

    return {"guia": guia, "comparacion": comparacion, "campos_prellenado": campos_prellenado}


@router.post("/admin/aplicar-cambios-guia/{property_id}")
async def aplicar_cambios_guia(property_id: str, payload: dict, x_admin_key: str | None = Header(default=None)):
    _verificar_admin_key(x_admin_key)
    campos = payload.get("campos") or {}
    if not campos:
        raise HTTPException(status_code=400, detail="No se especificó ningún campo a aplicar.")

    prop_actual = await supabase_client.obtener_property(property_id)
    if not prop_actual:
        raise HTTPException(status_code=404, detail="Propiedad no encontrada.")

    prop_actualizada = fuente_externa.aplicar_cambios(prop_actual, campos)

    try:
        await property_service.guardar_y_reindexar_property(prop_actualizada, origen="guia")
    except Exception as e:
        logger.error(f"Error guardando cambios aplicados de la guía en {property_id}: {e}")
        raise HTTPException(status_code=500, detail=f"No se pudo guardar: {e}")

    await _disparar_redeploy_sitio()
    return {"ok": True, "propiedad": prop_actualizada}

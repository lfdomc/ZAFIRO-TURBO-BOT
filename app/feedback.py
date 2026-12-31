"""
Retroalimentación — calificación 👍/👎 de las respuestas del bot.

Flujo en Telegram (quien califica es la persona que atiende al huésped):
  1. Tras cada respuesta, el mensaje de confianza lleva dos botones: 👍 / 👎.
  2. 👍 → queda como 'buena'.
  3. 👎 → pregunta qué falló (dato incorrecto / dato faltante / tono) y pide,
     de forma opcional, que responda a ese mensaje con cómo debió ser la
     respuesta. Esa sugerencia NO se aplica sola: queda en la sección
     Retroalimentación del panel para que un admin la revise.
  4. Si en vez de usar los botones le hace 'reply' al borrador del bot con su
     versión corregida (flujo de correcciones que ya existía), esa versión
     también queda como sugerencia de la fila (ver registrar_correccion_por_reply).

Todo es "mejor esfuerzo": un fallo acá nunca debe impedir que el bot responda.
"""
import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Header, HTTPException, Query

from app import admin, supabase_client, telegram_client
from app.admin import _verificar_admin_key

logger = logging.getLogger("feedback")
router = APIRouter()

# Costa Rica no tiene horario de verano: UTC-6 fijo. Se usa un offset fijo en
# vez de zoneinfo para no depender de que el contenedor tenga tzdata.
ZONA_CR = timezone(timedelta(hours=-6))

MOTIVOS = {"i": "dato_incorrecto", "f": "dato_faltante", "t": "tono"}
ETIQUETAS_MOTIVO = {"dato_incorrecto": "Dato incorrecto", "dato_faltante": "Dato faltante", "tono": "Tono"}

# Motivo que se deduce cuando la corrección llegó por reply y el clasificador
# (gemini_client.clasificar_correccion) dijo de qué tipo era.
MOTIVO_POR_TIPO_CORRECCION = {"informacion_faltante": "dato_faltante", "estilo": "tono"}


# ------------------------------------------------------------
# Botones
# ------------------------------------------------------------

def botones_calificacion(feedback_id: int) -> list[list[dict]]:
    return [[
        {"text": "👍 Buena", "callback_data": f"fb:{feedback_id}:b"},
        {"text": "👎 Mala", "callback_data": f"fb:{feedback_id}:m"},
    ]]


def botones_motivo(feedback_id: int) -> list[list[dict]]:
    return [
        [{"text": "Dato incorrecto", "callback_data": f"fbm:{feedback_id}:i"}],
        [{"text": "Dato faltante", "callback_data": f"fbm:{feedback_id}:f"}],
        [{"text": "No me gustó el tono", "callback_data": f"fbm:{feedback_id}:t"}],
        [{"text": "↩️ Volver", "callback_data": f"fbx:{feedback_id}"}],
    ]


def es_callback_de_feedback(cb_data: str) -> bool:
    return cb_data.startswith(("fb:", "fbm:", "fbx:"))


# ------------------------------------------------------------
# Registro y callbacks (lado Telegram)
# ------------------------------------------------------------

async def registrar_respuesta(
    telegram_id: str, chat_id: int, historial_message_id: int | None,
    property_id: str | None, unit_id: str | None, pregunta: str, respuesta: str,
    confianza: str | None, tipo_consulta: str | None,
) -> int | None:
    """Crea la fila sin calificar. None si no se pudo (entonces el bot manda
    el mensaje de confianza sin botones)."""
    try:
        return await supabase_client.registrar_feedback(
            telegram_id, chat_id, historial_message_id, property_id, unit_id,
            pregunta, respuesta, confianza, tipo_consulta,
        )
    except Exception as e:
        logger.error(f"Fallo registrando respuesta para feedback: {e}")
        return None


async def manejar_callback(callback: dict) -> None:
    """Procesa un toque de botón (fb:/fbm:/fbx:). Siempre responde el
    callback — si no, Telegram deja girando el reloj en el botón."""
    texto_aviso: str | None = None
    try:
        cb_data = callback.get("data", "")
        mensaje = callback.get("message") or {}
        chat_id = (mensaje.get("chat") or {}).get("id")
        message_id = mensaje.get("message_id")
        texto = mensaje.get("text") or ""
        partes = cb_data.split(":")
        prefijo, feedback_id = partes[0], int(partes[1])

        if chat_id is None or message_id is None:
            texto_aviso = "No pude procesar el botón."
        elif prefijo == "fb" and partes[2] == "b":
            ok = await supabase_client.actualizar_feedback(
                feedback_id, {"calificacion": "buena", "calificado_en": _ahora_iso()}, solo_sin_calificar=True,
            )
            if ok:
                await telegram_client.editar_mensaje(chat_id, message_id, f"{texto}\n\n👍 Calificada como buena. ¡Gracias!")
                texto_aviso = "Gracias ✅"
            else:
                await telegram_client.editar_mensaje(chat_id, message_id, texto)
                texto_aviso = "Esta respuesta ya estaba calificada."
        elif prefijo == "fb" and partes[2] == "m":
            await telegram_client.editar_botones(chat_id, message_id, botones_motivo(feedback_id))
            texto_aviso = "¿Qué falló?"
        elif prefijo == "fbx":
            await telegram_client.editar_botones(chat_id, message_id, botones_calificacion(feedback_id))
        elif prefijo == "fbm":
            motivo = MOTIVOS.get(partes[2])
            if not motivo:
                texto_aviso = "Opción no válida."
            else:
                ok = await supabase_client.actualizar_feedback(
                    feedback_id,
                    {"calificacion": "mala", "motivo": motivo, "calificado_en": _ahora_iso()},
                    solo_sin_calificar=True,
                )
                if not ok:
                    await telegram_client.editar_mensaje(chat_id, message_id, texto)
                    texto_aviso = "Esta respuesta ya estaba calificada."
                else:
                    await telegram_client.editar_mensaje(
                        chat_id, message_id, f"{texto}\n\n👎 Calificada como mala · {ETIQUETAS_MOTIVO[motivo]}",
                    )
                    prompt_id = await telegram_client.enviar_mensaje(
                        chat_id,
                        "✍️ Si querés, respondé a ESTE mensaje con cómo debió ser la respuesta "
                        "(queda en revisión, no cambia nada solo). Si no, ignoralo.",
                    )
                    if prompt_id:
                        await supabase_client.actualizar_feedback(feedback_id, {"prompt_message_id": prompt_id})
                    texto_aviso = "Anotado 👎"
    except Exception as e:
        logger.error(f"Fallo procesando botón de feedback ({callback.get('data')}): {e}")
    finally:
        try:
            await telegram_client.responder_callback(callback["id"], texto_aviso)
        except Exception as e:
            logger.warning(f"No se pudo responder el callback de feedback: {e}")


async def manejar_reply(chat_id: int, reply_to_message_id: int | None, texto: str) -> bool:
    """True si el mensaje era la respuesta a un pedido de '¿cómo debió ser la
    respuesta?' (y ya quedó guardado); False si no tiene que ver con feedback,
    para que el webhook siga con el flujo de siempre."""
    if not reply_to_message_id:
        return False
    try:
        fila = await supabase_client.obtener_feedback_por_prompt(reply_to_message_id)
        if not fila:
            return False
        sugerencia = (texto or "").strip()
        if sugerencia:
            await supabase_client.actualizar_feedback(fila["id"], {"respuesta_sugerida": sugerencia[:4000]})
            await telegram_client.enviar_mensaje(chat_id, "✅ Listo, la guardé para revisión. ¡Gracias!")
        return True
    except Exception as e:
        logger.error(f"Fallo guardando sugerencia de feedback: {e}")
        return True  # era un reply a nuestro pedido: no se trata como pregunta nueva


async def registrar_correccion_por_reply(reply_to_message_id: int, texto_editado: str, tipo: str) -> None:
    """Cuando la persona corrige el borrador haciéndole reply (flujo que ya
    existía), esa versión también es la 'respuesta que Sofía cambiaría'.
    Si la fila no estaba calificada se marca como mala con el motivo que
    dedujo el clasificador; una calificación previa nunca se pisa."""
    motivo = MOTIVO_POR_TIPO_CORRECCION.get(tipo)
    if not motivo:
        return
    try:
        fila = await supabase_client.obtener_feedback_por_respuesta(reply_to_message_id)
        if not fila:
            return
        campos: dict = {"respuesta_sugerida": texto_editado[:4000]}
        if not fila.get("calificacion"):
            campos.update({"calificacion": "mala", "motivo": motivo, "calificado_en": _ahora_iso()})
        await supabase_client.actualizar_feedback(fila["id"], campos)
    except Exception as e:
        logger.error(f"Fallo registrando corrección por reply en feedback: {e}")


def _ahora_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ------------------------------------------------------------
# Métricas (puras, para poder probarlas sin red)
# ------------------------------------------------------------

def _fecha_cr(creado_en: str) -> str:
    dt = datetime.fromisoformat(creado_en.replace("Z", "+00:00"))
    return dt.astimezone(ZONA_CR).date().isoformat()


def _pct(parte: int, total: int) -> int | None:
    return round(parte / total * 100) if total else None


def calcular_resumen(filas: list[dict], dias: int, hoy: datetime, nombres_propiedad: dict[str, str]) -> dict:
    """Agrega las filas de feedback de los últimos `dias` días (hoy incluido,
    en hora de Costa Rica) en lo que muestra la sección Retroalimentación."""
    hoy_cr = hoy.astimezone(ZONA_CR).date()
    fechas = [(hoy_cr - timedelta(days=dias - 1 - i)).isoformat() for i in range(dias)]
    por_dia = {f: {"fecha": f, "buenas": 0, "malas": 0, "sin_calificar": 0} for f in fechas}
    por_motivo = {"dato_incorrecto": 0, "dato_faltante": 0, "tono": 0, "sin_motivo": 0}
    por_propiedad: dict[str, dict] = {}
    buenas = malas = sin_calificar = por_revisar = 0

    for fila in filas:
        calificacion = fila.get("calificacion")
        clave = {"buena": "buenas", "mala": "malas"}.get(calificacion, "sin_calificar")
        fecha = _fecha_cr(fila["creado_en"])
        if fecha in por_dia:
            por_dia[fecha][clave] += 1
        if calificacion == "buena":
            buenas += 1
        elif calificacion == "mala":
            malas += 1
            por_motivo[fila.get("motivo") if fila.get("motivo") in por_motivo else "sin_motivo"] += 1
            if fila.get("estado") == "pendiente":
                por_revisar += 1
        else:
            sin_calificar += 1
        pid = fila.get("property_id")
        if pid and calificacion in ("buena", "mala"):
            registro = por_propiedad.setdefault(pid, {"property_id": pid, "buenas": 0, "malas": 0})
            registro["buenas" if calificacion == "buena" else "malas"] += 1

    calificadas = buenas + malas
    total = calificadas + sin_calificar
    propiedades = []
    for pid, r in por_propiedad.items():
        propiedades.append({
            **r, "nombre": nombres_propiedad.get(pid) or pid,
            "pct_buenas": _pct(r["buenas"], r["buenas"] + r["malas"]),
        })
    propiedades.sort(key=lambda r: (-r["malas"], r["nombre"]))

    return {
        "dias": dias, "desde": fechas[0], "hasta": fechas[-1],
        "total": total, "calificadas": calificadas, "buenas": buenas, "malas": malas,
        "sin_calificar": sin_calificar,
        "pct_buenas": _pct(buenas, calificadas), "pct_calificadas": _pct(calificadas, total),
        "por_revisar": por_revisar,
        "por_motivo": por_motivo, "por_dia": list(por_dia.values()), "por_propiedad": propiedades,
    }


def _inicio_periodo(dias: int, hoy: datetime) -> datetime:
    """Medianoche de Costa Rica del primer día del período, en UTC."""
    hoy_cr = hoy.astimezone(ZONA_CR)
    inicio = (hoy_cr - timedelta(days=dias - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return inicio.astimezone(timezone.utc)


async def _nombres_propiedad() -> dict[str, str]:
    try:
        return {p["id"]: p["nombre"] for p in await supabase_client.listar_propiedades_resumen()}
    except Exception as e:
        logger.warning(f"No se pudieron traer los nombres de propiedades para feedback: {e}")
        return {}


# ------------------------------------------------------------
# Endpoints del panel (sección Retroalimentación)
# ------------------------------------------------------------

DIAS_BUENAS_VISIBLES = 7
_ultima_limpieza: datetime | None = None


async def _limpiar_buenas_si_toca() -> None:
    """Las respuestas buenas no hay que trabajarlas: pasados 7 días se les quita el
    texto y salen de la lista 'Buenas', pero siguen contando en el resumen y los
    gráficos. Corre al abrir la sección, como máximo una vez cada 6 horas."""
    global _ultima_limpieza
    ahora = datetime.now(timezone.utc)
    if _ultima_limpieza and ahora - _ultima_limpieza < timedelta(hours=6):
        return
    _ultima_limpieza = ahora
    vaciadas = await supabase_client.vaciar_buenas_antiguas(ahora - timedelta(days=DIAS_BUENAS_VISIBLES))
    if vaciadas:
        logger.info(f"Se vació el texto de {vaciadas} respuestas buenas de más de {DIAS_BUENAS_VISIBLES} días.")


@router.get("/feedback/resumen")
async def resumen(dias: int = Query(30, ge=1, le=180), x_admin_key: str | None = Header(default=None)):
    _verificar_admin_key(x_admin_key)
    await _limpiar_buenas_si_toca()
    ahora = datetime.now(timezone.utc)
    filas = await supabase_client.listar_feedback(
        _inicio_periodo(dias, ahora), columnas="creado_en,calificacion,motivo,property_id,estado", limite=20000,
    )
    return calcular_resumen(filas, dias, ahora, await _nombres_propiedad())


@router.get("/feedback/lista")
async def lista(
    dias: int = Query(30, ge=1, le=180),
    calificacion: str = Query("mala", pattern="^(mala|buena|todas)$"),
    estado: str = Query("pendiente", pattern="^(pendiente|revisada|en_ficha|todas)$"),
    limite: int = Query(100, ge=1, le=300),
    x_admin_key: str | None = Header(default=None),
):
    _verificar_admin_key(x_admin_key)
    await _limpiar_buenas_si_toca()
    filtros = "&pregunta=neq."  # las buenas ya vaciadas no se listan
    if calificacion != "todas":
        filtros += f"&calificacion=eq.{calificacion}"
    if estado != "todas":
        filtros += f"&estado=eq.{estado}"
    filas = await supabase_client.listar_feedback(_inicio_periodo(dias, datetime.now(timezone.utc)), filtros=filtros, limite=limite)
    nombres = await _nombres_propiedad()
    for f in filas:
        f["nombre_propiedad"] = nombres.get(f.get("property_id")) or f.get("property_id")
    return filas


@router.post("/feedback/{feedback_id}/revisada")
async def marcar_revisada(feedback_id: int, x_admin_key: str | None = Header(default=None)):
    """Cierra el caso sin cambiar ninguna ficha (por ejemplo, ya se corrigió a mano)."""
    _verificar_admin_key(x_admin_key)
    if not await supabase_client.actualizar_feedback(feedback_id, {"estado": "revisada"}):
        raise HTTPException(status_code=404, detail="Respuesta no encontrada.")
    return {"ok": True}


@router.delete("/feedback/{feedback_id}")
async def borrar_feedback(feedback_id: int, x_admin_key: str | None = Header(default=None)):
    """Borra la respuesta calificada (pruebas, o algo que no se va a trabajar). No toca
    ninguna ficha: si ya se guardó en la ficha, ese dato se queda ahí."""
    _verificar_admin_key(x_admin_key)
    if not await supabase_client.eliminar_feedback(feedback_id):
        raise HTTPException(status_code=404, detail="Respuesta no encontrada.")
    return {"ok": True}


@router.post("/feedback/{feedback_id}/guardar-en-ficha")
async def guardar_en_ficha(feedback_id: int, payload: dict | None = None, x_admin_key: str | None = Header(default=None)):
    """Guarda la respuesta correcta en la ficha de la casa, por el mismo camino
    que el panel de Vacíos de información (queda en 'Preguntas de huéspedes ya
    resueltas', se reindexa y Sofía ya la usa). La respuesta es la sugerida en
    Telegram, o la que se mande en el cuerpo (el admin puede ajustarla antes)."""
    _verificar_admin_key(x_admin_key)
    fila = await supabase_client.obtener_feedback(feedback_id)
    if not fila:
        raise HTTPException(status_code=404, detail="Respuesta no encontrada.")
    property_id = fila.get("property_id")
    if not property_id:
        raise HTTPException(status_code=400, detail="No se identificó la casa de esta consulta; no hay ficha donde guardarla.")
    respuesta = ((payload or {}).get("respuesta") or fila.get("respuesta_sugerida") or "").strip()
    if not respuesta:
        raise HTTPException(status_code=400, detail="Falta la respuesta correcta para guardar.")

    unit_id = fila.get("unit_id")
    pregunta = (fila.get("pregunta") or "").strip()[:500]
    await supabase_client.registrar_vacio_informacion(property_id, unit_id, pregunta)
    vacios = await supabase_client.listar_vacios_informacion(solo_abiertos=True)
    vacio = next(
        (v for v in vacios if v.get("property_id") == property_id and v.get("unit_id") == unit_id
         and (v.get("pregunta") or "").strip() == pregunta),
        None,
    )
    if not vacio:
        raise HTTPException(status_code=500, detail="No se pudo preparar la pregunta para guardarla en la ficha.")

    await admin.responder_vacio_informacion(vacio["id"], {"respuesta": respuesta}, x_admin_key)
    await supabase_client.actualizar_feedback(feedback_id, {"estado": "en_ficha", "respuesta_sugerida": respuesta})
    return {"ok": True}

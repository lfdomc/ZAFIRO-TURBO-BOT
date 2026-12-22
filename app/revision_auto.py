"""
Revisión automática de lo que quedó "por revisar".

Problema: la lista "Por revisar — confianza media o baja" del Dashboard y los
vacíos de información guardan preguntas que Sofía no pudo contestar EN ESE
MOMENTO. Cuando después se carga la información en la ficha, esas preguntas
seguían apareciendo como pendientes aunque el app ya las contestara.

Solución: se vuelve a hacer cada pregunta contra la información actual, igual
que en vivo (misma detección de casa, misma búsqueda de fragmentos), y un juez
estricto decide si los fragmentos contienen el dato pedido.
  - Consultas del Dashboard: el resultado se guarda en consultas_revision_auto.
    Las resueltas salen de la lista (y quedan en "Resueltas automáticamente",
    con la frase que lo demuestra, para poder auditarlas o reabrirlas).
  - Vacíos de información abiertos: se cierran con la evidencia como respuesta.

Cuándo corre: tras cualquier cambio de contenido (hook en admin), desde el botón
"Revisar ahora" del Dashboard, o cuando el informe detecta consultas sin revisar.
Solo se revisa de nuevo lo que cambió desde la última revisión.

Principio de seguridad: ante la duda NO se resuelve. Un falso "pendiente" cuesta un
vistazo; un falso "resuelto" esconde un hueco real.
"""
import asyncio
import json
import logging
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable

from fastapi import APIRouter, Header, HTTPException

from app import gemini_client, supabase_client
from app.supabase_client import TIPOS_REVISABLES_AUTO  # noqa: F401  (re-exportado para tests)

logger = logging.getLogger("revision_auto")
router = APIRouter()

DIAS_ATRAS = 90
MAX_POR_CORRIDA = 40
FRAGMENTOS_POR_BUSQUEDA = 12
PREFIJO_VACIO = "[Resuelta automáticamente] "
ESPERA_ENTRE_ITEMS = 0.2

Detector = Callable[[str], Awaitable[tuple[str | None, str | None, list[str]]]]
_detector: Detector | None = None

_estado: dict = {
    "corriendo": False, "total": 0, "hechas": 0, "resueltas": 0, "vacios_resueltos": 0,
    "error": None, "terminado_en": None,
}
_programada = False
_repetir = False
_vacios_revisados: dict[str, datetime] = {}  # en memoria: id de vacío -> última revisión

SYSTEM_JUEZ = (
    "Sos un verificador estricto de la base de conocimiento de propiedades de alquiler vacacional. "
    "Recibís una PREGUNTA (escrita por el equipo que atiende huéspedes) y la INFORMACIÓN registrada de la propiedad. "
    "Decidí si la información responde la pregunta con un dato concreto y explícito.\n"
    "Reglas:\n"
    "- contesta=true SOLO si el dato pedido aparece escrito en la información: un precio, un horario, un sí/no explícito, "
    "una ubicación, una regla.\n"
    "- Si la pregunta pide una descripción o información general de la propiedad y la información incluye un texto de "
    "descripción o de mercadeo de esa propiedad, contesta=true y la evidencia es una frase de ese texto.\n"
    "- Una pregunta y un dato cuentan como el mismo tema aunque estén escritos distinto (por ejemplo 'velocidad de internet' "
    "y 'velocidad internet : 400 mbps simétricos' o 'WiFi').\n"
    "- Si la información solo trata el tema en general, si el dato está incompleto, si hay que suponer o inferir, o si la "
    "respuesta depende de una aprobación o de la disponibilidad del momento, contesta=false.\n"
    "- Si la pregunta no es una consulta de información (es un reclamo, un pedido de reparación o una frase suelta), contesta=false.\n"
    "- En evidencia copiá TEXTUAL, de la información, la frase corta (máximo 200 caracteres) que contiene el dato. "
    "Si contesta=false dejá evidencia vacía.\n"
    'Respondé ÚNICAMENTE con JSON, sin texto extra ni bloques de código: {"contesta": true, "evidencia": "..."}'
)


# ------------------------------------------------------------
# Piezas puras (probables sin red)
# ------------------------------------------------------------

def _normalizar(texto: str) -> str:
    sin_tildes = unicodedata.normalize("NFD", texto.lower())
    return re.sub(r"\s+", " ", "".join(c for c in sin_tildes if unicodedata.category(c) != "Mn")).strip()


def parsear_veredicto(respuesta: str) -> tuple[bool, str]:
    """(contesta, evidencia) a partir de lo que devolvió el juez. Cualquier
    cosa rara cuenta como 'no contesta'."""
    try:
        # Gemini a veces envuelve el JSON en texto o en un bloque de código: se toma el primer {...}.
        coincidencia = re.search(r"\{.*\}", respuesta, flags=re.DOTALL)
        datos = json.loads(coincidencia.group(0) if coincidencia else "")
        contesta = datos.get("contesta")
        if isinstance(contesta, str):
            contesta = contesta.strip().lower() == "true"
        return contesta is True, str(datos.get("evidencia") or "").strip()
    except Exception:
        return False, ""


def evidencia_respaldada(evidencia: str, contexto: str) -> bool:
    """Defensa contra un juez que inventa: la evidencia que cita tiene que estar
    realmente en la información (al menos 70 % de sus palabras de 4+ letras)."""
    palabras = [w for w in re.findall(r"\w+", _normalizar(evidencia)) if len(w) >= 4]
    if len(palabras) < 3:
        return False
    texto = _normalizar(contexto)
    return sum(1 for w in palabras if w in texto) / len(palabras) >= 0.7


def necesita_revision(
    estado: dict | None, ultimas: dict[str, datetime], general: datetime | None,
) -> bool:
    """¿Hay que (volver a) revisar esta consulta? Sí si nunca se revisó, o si
    estaba pendiente y la información de su casa (o la general) cambió después."""
    if estado is None:
        return True
    if estado.get("fijada") or estado.get("resultado") == "resuelta":
        return False
    revisado = supabase_client._parsear_fecha(estado.get("revisado_en"))
    if revisado is None:
        return True
    return _cambio_posterior(estado.get("property_id"), revisado, ultimas, general)


def _cambio_posterior(
    property_id: str | None, desde: datetime, ultimas: dict[str, datetime], general: datetime | None,
) -> bool:
    fechas = [general]
    fechas.append(ultimas.get(property_id) if property_id else max(ultimas.values(), default=None))
    return any(f is not None and f > desde for f in fechas)


def _construir_contexto(fragmentos: list[dict]) -> str:
    partes = []
    for f in fragmentos:
        etiqueta = f.get("nombre_propiedad") or "General"
        if f.get("nombre_unidad"):
            etiqueta += f" — {f['nombre_unidad']}"
        partes.append(f"[{etiqueta} | {f.get('categoria', '')}] {f.get('contenido', '')}")
    return "\n\n".join(partes)


# ------------------------------------------------------------
# Evaluación de una pregunta
# ------------------------------------------------------------

def registrar_detector(detector: Detector) -> None:
    """main.py entrega su detector de casa/unidad (el mismo del bot en vivo)."""
    global _detector
    _detector = detector


async def evaluar(pregunta: str, property_id: str | None) -> dict | None:
    """{'resultado': 'resuelta'|'pendiente'|'sin_casa', 'property_id', 'evidencia'}.
    None si no se pudo evaluar por un fallo técnico (no se guarda nada: se reintenta)."""
    pregunta = (pregunta or "").strip()
    if not property_id and _detector is not None:
        property_id, _, _ = await _detector(pregunta)
    if not property_id:
        return {"resultado": "sin_casa", "property_id": None, "evidencia": None}

    embedding = await gemini_client.generar_embedding(pregunta)
    if not embedding:
        return None
    fragmentos = await supabase_client.buscar_contexto_semantico(
        pregunta, embedding, match_count=FRAGMENTOS_POR_BUSQUEDA, audiencia="admin", property_id=property_id,
    )
    contexto = _construir_contexto(fragmentos)
    if not contexto:
        return {"resultado": "pendiente", "property_id": property_id, "evidencia": None}

    veredicto = await gemini_client.generar_respuesta(
        [{"role": "user", "parts": [{"text": f"PREGUNTA:\n{pregunta}\n\nINFORMACIÓN DE LA PROPIEDAD:\n{contexto}"}]}],
        system_instruction=SYSTEM_JUEZ, temperatura=0.0,
    )
    contesta, evidencia = parsear_veredicto(veredicto)
    if contesta and evidencia_respaldada(evidencia, contexto):
        return {"resultado": "resuelta", "property_id": property_id, "evidencia": evidencia}
    return {"resultado": "pendiente", "property_id": property_id, "evidencia": None}


# ------------------------------------------------------------
# Corrida completa
# ------------------------------------------------------------

def obtener_estado() -> dict:
    return dict(_estado)


async def correr(forzar: bool = False) -> dict:
    """Revisa lo que cambió desde la última revisión. Una sola corrida a la vez.
    forzar=True (botón 'Revisar ahora') vuelve a evaluar también lo que quedó pendiente
    aunque nada haya cambiado; lo resuelto y lo reabierto a mano nunca se toca."""
    global _repetir
    if _estado["corriendo"]:
        _repetir = True  # algo cambió mientras corría: una pasada más al terminar
        return obtener_estado()
    _estado.update(corriendo=True, total=0, hechas=0, resueltas=0, vacios_resueltos=0, error=None)
    try:
        ahora = datetime.now(timezone.utc)
        ultimas, general = await supabase_client.ultimas_modificaciones()

        filas = await supabase_client.listar_consultas_para_revision(ahora - timedelta(days=DIAS_ATRAS))
        estados = await supabase_client.listar_estados_revision([f["id"] for f in filas])
        consultas = [f for f in filas if _consulta_por_revisar(estados.get(f["id"]), ultimas, general, forzar)][:MAX_POR_CORRIDA]

        vacios = [
            v for v in await supabase_client.listar_vacios_informacion(solo_abiertos=True)
            if v.get("property_id") and (forzar or _vacio_por_revisar(v, ultimas, general))
        ][:MAX_POR_CORRIDA]

        _estado["total"] = len(consultas) + len(vacios)

        for fila in consultas:
            try:
                res = await evaluar(fila.get("contenido") or "", fila.get("property_id"))
                if res is not None:
                    await supabase_client.guardar_estado_revision(
                        fila["id"], res["resultado"], res["property_id"], res["evidencia"],
                    )
                    if res["resultado"] == "resuelta":
                        _estado["resueltas"] += 1
            except Exception as e:
                logger.warning(f"No se pudo revisar la consulta {fila.get('id')}: {e}")
            _estado["hechas"] += 1
            await asyncio.sleep(ESPERA_ENTRE_ITEMS)

        for vacio in vacios:
            try:
                res = await evaluar(vacio.get("pregunta") or "", vacio["property_id"])
                if res is not None:
                    _vacios_revisados[vacio["id"]] = datetime.now(timezone.utc)
                    if res["resultado"] == "resuelta":
                        await supabase_client.resolver_vacio_informacion(vacio["id"], PREFIJO_VACIO + res["evidencia"])
                        _estado["vacios_resueltos"] += 1
            except Exception as e:
                logger.warning(f"No se pudo revisar el vacío {vacio.get('id')}: {e}")
            _estado["hechas"] += 1
            await asyncio.sleep(ESPERA_ENTRE_ITEMS)
    except Exception as e:
        logger.error(f"Falló la revisión automática: {e}")
        _estado["error"] = str(e)
    finally:
        _estado["corriendo"] = False
        _estado["terminado_en"] = datetime.now(timezone.utc).isoformat()

    if _repetir:
        _repetir = False
        programar(5)
    return obtener_estado()


def _consulta_por_revisar(estado: dict | None, ultimas: dict, general: datetime | None, forzar: bool) -> bool:
    if forzar and estado is not None and not estado.get("fijada") and estado.get("resultado") != "resuelta":
        return True
    return necesita_revision(estado, ultimas, general)


def _vacio_por_revisar(vacio: dict, ultimas: dict[str, datetime], general: datetime | None) -> bool:
    ultima = _vacios_revisados.get(vacio["id"])
    return ultima is None or _cambio_posterior(vacio.get("property_id"), ultima, ultimas, general)


async def _tarea_programada(segundos: float) -> None:
    global _programada
    try:
        await asyncio.sleep(segundos)
    finally:
        _programada = False
    await correr()


def programar(segundos: float = 20) -> None:
    """Agenda una revisión en segundo plano; varias llamadas seguidas (varios
    guardados, una reindexación masiva) se juntan en una sola. Nunca lanza."""
    global _programada, _repetir
    if _estado["corriendo"]:
        _repetir = True
        return
    if _programada:
        return
    try:
        asyncio.get_running_loop().create_task(_tarea_programada(segundos))
        _programada = True
    except RuntimeError:
        pass  # sin event loop (por ejemplo, en un script): no hay nada que agendar


# ------------------------------------------------------------
# Endpoints
# ------------------------------------------------------------

def _verificar(x_admin_key: str | None) -> None:
    from app.admin import _verificar_admin_key  # import tardío: admin importa este módulo
    _verificar_admin_key(x_admin_key)


@router.post("/admin/revision-auto")
async def iniciar(x_admin_key: str | None = Header(default=None)):
    """Botón 'Revisar ahora': arranca la revisión en segundo plano."""
    _verificar(x_admin_key)
    if _estado["corriendo"]:
        raise HTTPException(status_code=409, detail="Ya hay una revisión en curso.")
    asyncio.get_running_loop().create_task(correr(forzar=True))
    return {**obtener_estado(), "corriendo": True}


@router.get("/admin/revision-auto/estado")
async def estado(x_admin_key: str | None = Header(default=None)):
    _verificar(x_admin_key)
    return obtener_estado()


@router.post("/admin/revision-auto/{historial_id}/reabrir")
async def reabrir(historial_id: int, x_admin_key: str | None = Header(default=None)):
    """Devuelve una consulta resuelta automáticamente a 'por revisar' y la fija:
    el app ya no vuelve a darla por resuelta sola."""
    _verificar(x_admin_key)
    estados = await supabase_client.listar_estados_revision([historial_id])
    previo = estados.get(historial_id)
    if not previo:
        raise HTTPException(status_code=404, detail="Esa consulta no tiene revisión automática.")
    if not await supabase_client.guardar_estado_revision(
        historial_id, "pendiente", previo.get("property_id"), None, fijada=True,
    ):
        raise HTTPException(status_code=500, detail="No se pudo reabrir la consulta.")
    return {"ok": True}


@router.post("/admin/revision-auto/{historial_id}/responder")
async def responder(historial_id: int, payload: dict, x_admin_key: str | None = Header(default=None)):
    """Contesta desde el Dashboard una pregunta 'por revisar': la respuesta se guarda
    en la ficha de la casa por el mismo camino que el panel de Vacíos de información
    (queda en 'Preguntas de huéspedes ya resueltas', se reindexa y Sofía ya la usa) y
    la pregunta sale de la lista. Si la casa no se había identificado, se manda property_id."""
    _verificar(x_admin_key)
    respuesta = (payload.get("respuesta") or "").strip()
    if not respuesta:
        raise HTTPException(status_code=400, detail="Falta 'respuesta'.")
    fila = await supabase_client.obtener_consulta_historial(historial_id)
    if not fila:
        raise HTTPException(status_code=404, detail="Consulta no encontrada.")
    property_id = (payload.get("property_id") or fila.get("property_id") or "").strip() or None
    if not property_id:
        raise HTTPException(status_code=400, detail="Elegí la casa a la que corresponde la pregunta.")
    unit_id = fila.get("unit_id") if property_id == fila.get("property_id") else None
    pregunta = (fila.get("contenido") or "").strip()[:500]

    await supabase_client.registrar_vacio_informacion(property_id, unit_id, pregunta)
    vacio = next(
        (v for v in await supabase_client.listar_vacios_informacion(solo_abiertos=True)
         if v.get("property_id") == property_id and v.get("unit_id") == unit_id
         and (v.get("pregunta") or "").strip() == pregunta),
        None,
    )
    if not vacio:
        raise HTTPException(status_code=500, detail="No se pudo preparar la pregunta para guardarla en la ficha.")

    from app import admin  # import tardío: admin importa este módulo
    await admin.responder_vacio_informacion(vacio["id"], {"respuesta": respuesta}, x_admin_key)
    if not await supabase_client.guardar_estado_revision(historial_id, "resuelta", property_id, respuesta):
        logger.warning(f"Respuesta guardada en la ficha, pero no se pudo marcar la consulta {historial_id} como resuelta.")
    return {"ok": True}

"""Lector automático del portal de Zafiro PM (foto de reservas para el multicalendario).

El portal (Next.js + Supabase Auth) no ofrece enlaces iCal ni API de reservas, pero el HTML de
/dashboard/calendario ya trae cada reserva en un atributo `title`:
    "<huésped> · <origen> · YYYY-MM-DD → YYYY-MM-DD · N noches[ · nota]"
dentro de una fila `cal-row` cuyo nombre sale de `aria-label="Resaltar la fila de <casa>"`.

Flujo a las horas fijas de Costa Rica ZAFIRO_PM_HORAS (por defecto 6, 12 y 19):
  1. Descubre la URL de Supabase y la clave pública (anon) desde los scripts de /login.
  2. Inicia sesión con ZAFIRO_PM_USUARIO / ZAFIRO_PM_CLAVE (variables de Railway; nunca se registran).
  3. Pide /dashboard/calendario con la cookie de sesión y extrae las filas.
  4. Guarda la foto con la misma lógica que la carga manual (ical_calendarios.normalizar_foto).
Sin las dos variables, el lector queda apagado. Si el portal cambia su HTML, la lectura falla con un
error claro y la foto anterior se conserva.
"""
import asyncio
import base64
import html
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Header, HTTPException, Query

from app import ical_calendarios, supabase_client

logger = logging.getLogger(__name__)
router = APIRouter()

URL_PORTAL = os.getenv("ZAFIRO_PM_URL", "https://auditoria.zafiropm.com").rstrip("/")
ZONA_CR = timezone(timedelta(hours=-6))  # Costa Rica no tiene horario de verano
HORAS_POR_DEFECTO = (6, 12, 19)
REINTENTO_MINUTOS = 30  # un solo reintento si la lectura falla por algo que puede ser pasajero
MAX_EDAD_AL_ARRANCAR_H = 6  # al arrancar se lee de inmediato si la foto es más vieja que esto (o no hay)
MAX_HTML = 5_000_000
MAX_SCRIPTS = 40
LIMITE_COOKIE = 3180  # tamaño de cada trozo de cookie que usa @supabase/ssr
MINIMO_PREVIO = 20  # con una foto previa más chica que esto no se aplica la protección de caída
PROPORCION_MINIMA = 0.5  # si la lectura trae menos de esta proporción de la foto previa, se descarta

_estado: dict = {
    "corriendo": False, "ultimo_intento": None, "ultimo_ok": None, "ultimo_error": None,
    "filas_leidas": 0, "reservas_guardadas": 0, "sin_equivalencia": {}, "reintentable": False,
}
_tarea_bucle: asyncio.Task | None = None


class ErrorPortal(Exception):
    """Error esperable al leer el portal; el mensaje se muestra tal cual en el panel.
    reintentable=False en los casos donde repetir no sirve o puede bloquear la cuenta (clave rechazada)."""

    def __init__(self, mensaje: str, reintentable: bool = True):
        super().__init__(mensaje)
        self.reintentable = reintentable


def _usuario() -> str:
    return (os.getenv("ZAFIRO_PM_USUARIO") or "").strip()


def _clave() -> str:
    return os.getenv("ZAFIRO_PM_CLAVE") or ""


def configurado() -> bool:
    return bool(_usuario() and _clave())


def horas_programadas() -> list[int]:
    """Horas del día (hora de Costa Rica) en que se lee el portal. ZAFIRO_PM_HORAS="6,12,19" por defecto."""
    horas = set()
    for trozo in os.getenv("ZAFIRO_PM_HORAS", "").split(","):
        trozo = trozo.strip()
        if trozo.isdigit() and 0 <= int(trozo) <= 23:
            horas.add(int(trozo))
    return sorted(horas) or list(HORAS_POR_DEFECTO)


def proxima_lectura(ahora: datetime | None = None) -> datetime:
    """Próxima hora programada (estrictamente posterior a `ahora`), en hora de Costa Rica."""
    ahora = (ahora or datetime.now(timezone.utc)).astimezone(ZONA_CR)
    for dia in (0, 1):
        for h in horas_programadas():
            candidata = (ahora + timedelta(days=dia)).replace(hour=h, minute=0, second=0, microsecond=0)
            if candidata > ahora:
                return candidata
    raise RuntimeError("sin horas programadas")  # inalcanzable: horas_programadas nunca está vacía


# ------------------------------------------------------------
# Lectura del HTML
# ------------------------------------------------------------
_RE_FILA = re.compile(r'<div class="cal-row[^"]*"')
_RE_CASA = re.compile(r'aria-label="Resaltar la fila de ([^"]*)"')
_RE_RESERVA = re.compile(r'<div[^>]*class="cal-resv(?:\s[^"]*)?"[^>]*>')
_RE_TITULO = re.compile(r'\btitle="([^"]*)"')
_RE_RANGO = re.compile(r"^(\d{4}-\d{2}-\d{2})\s*→\s*(\d{4}-\d{2}-\d{2})$")


def parsear_calendario(texto: str) -> list[list[str]]:
    """Devuelve las filas [casa, huésped, origen, entrada, salida, nota] del HTML del calendario.
    Las reservas con un título que no se entiende se omiten (las cuenta el llamador por diferencia)."""
    filas: list[list[str]] = []
    for segmento in _RE_FILA.split(texto)[1:]:
        m = _RE_CASA.search(segmento)
        if not m:
            continue
        casa = html.unescape(m.group(1)).strip()
        for etiqueta in _RE_RESERVA.findall(segmento):
            t = _RE_TITULO.search(etiqueta)
            if not t:
                continue
            partes = [p.strip() for p in html.unescape(t.group(1)).split(" · ")]
            idx = next((i for i, p in enumerate(partes) if _RE_RANGO.match(p)), None)
            if idx is None or idx < 2:
                continue
            entrada, salida = _RE_RANGO.match(partes[idx]).groups()
            huesped = " · ".join(partes[: idx - 1])
            origen = partes[idx - 1]
            # partes[idx + 1] es "N noches"; lo que sigue es la nota (se ignora el aviso de cambio de día)
            notas = [p for p in partes[idx + 2:] if p and not p.lower().startswith("turnover")]
            filas.append([casa, huesped, origen, entrada, salida, " · ".join(notas)])
    return filas


# ------------------------------------------------------------
# Sesión en el portal (Supabase Auth)
# ------------------------------------------------------------
_RE_SRC = re.compile(r'(?:src|href)="(/_next/static/[^"]+\.js[^"]*)"')
_RE_SUPABASE = re.compile(r"https://([a-z0-9]{20})\.supabase\.co")
_RE_JWT = re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.([A-Za-z0-9_-]{10,})\.[A-Za-z0-9_-]{10,}")


def _es_clave_anon(token: str, carga: str) -> bool:
    try:
        relleno = carga + "=" * (-len(carga) % 4)
        return json.loads(base64.urlsafe_b64decode(relleno)).get("role") == "anon"
    except Exception:
        return False


async def _descubrir_supabase(client: httpx.AsyncClient) -> tuple[str, str]:
    """(url de Supabase, clave pública anon) leídas de los scripts de la página de ingreso.
    Se pueden fijar con ZAFIRO_PM_SUPABASE_URL y ZAFIRO_PM_SUPABASE_KEY."""
    url_env, clave_env = os.getenv("ZAFIRO_PM_SUPABASE_URL", "").strip(), os.getenv("ZAFIRO_PM_SUPABASE_KEY", "").strip()
    if url_env and clave_env:
        return url_env.rstrip("/"), clave_env
    resp = await client.get(f"{URL_PORTAL}/login")
    if resp.status_code != 200:
        raise ErrorPortal(f"No se pudo abrir la página de ingreso del portal (HTTP {resp.status_code}).")
    url = url_env or None
    clave = clave_env or None
    for ruta in list(dict.fromkeys(_RE_SRC.findall(resp.text)))[:MAX_SCRIPTS]:
        if url and clave:
            break
        try:
            js = (await client.get(f"{URL_PORTAL}{ruta}")).text
        except httpx.HTTPError:
            continue
        if not url:
            m = _RE_SUPABASE.search(js)
            url = m.group(0) if m else None
        if not clave:
            for m in _RE_JWT.finditer(js):
                if _es_clave_anon(m.group(0), m.group(1)):
                    clave = m.group(0)
                    break
    if not (url and clave):
        raise ErrorPortal("No pude encontrar la conexión de ingreso en el portal (cambió su diseño). Hay que revisar el lector.")
    return url, clave


async def _iniciar_sesion(client: httpx.AsyncClient, url: str, clave_publica: str) -> dict:
    resp = await client.post(
        f"{url}/auth/v1/token?grant_type=password",
        json={"email": _usuario(), "password": _clave()},
        headers={"apikey": clave_publica, "Content-Type": "application/json"},
    )
    if resp.status_code in (400, 401, 422):
        raise ErrorPortal("El portal rechazó el usuario o la clave (revisá ZAFIRO_PM_USUARIO y ZAFIRO_PM_CLAVE).", reintentable=False)
    if resp.status_code != 200:
        raise ErrorPortal(f"El ingreso al portal falló (HTTP {resp.status_code}).")
    sesion = resp.json()
    if not isinstance(sesion, dict) or not sesion.get("access_token"):
        raise ErrorPortal("El portal no devolvió una sesión válida.")
    return sesion


def cabecera_cookie(url_supabase: str, sesion: dict) -> str:
    """Cookie de sesión tal como la escribe @supabase/ssr: sb-<ref>-auth-token = base64-<json en base64url>,
    partida en trozos .0, .1... si es larga."""
    ref = urlparse(url_supabase).hostname.split(".")[0]
    valor = "base64-" + base64.urlsafe_b64encode(json.dumps(sesion, separators=(",", ":")).encode()).decode().rstrip("=")
    nombre = f"sb-{ref}-auth-token"
    if len(valor) <= LIMITE_COOKIE:
        return f"{nombre}={valor}"
    trozos = [valor[i:i + LIMITE_COOKIE] for i in range(0, len(valor), LIMITE_COOKIE)]
    return "; ".join(f"{nombre}.{i}={t}" for i, t in enumerate(trozos))


async def leer_portal(client: httpx.AsyncClient) -> list[list[str]]:
    """Inicia sesión, descarga el calendario y devuelve sus filas."""
    url, clave_publica = await _descubrir_supabase(client)
    sesion = await _iniciar_sesion(client, url, clave_publica)
    resp = await client.get(f"{URL_PORTAL}/dashboard/calendario", headers={"Cookie": cabecera_cookie(url, sesion)})
    if resp.status_code in (301, 302, 303, 307, 308) or "/login" in str(resp.url):
        raise ErrorPortal("El portal no aceptó la sesión y mandó de vuelta al ingreso.")
    if resp.status_code != 200:
        raise ErrorPortal(f"El calendario del portal respondió HTTP {resp.status_code}.")
    if len(resp.content) > MAX_HTML:
        raise ErrorPortal("La página del calendario es más grande de lo esperado.")
    if "cal-row" not in resp.text:
        raise ErrorPortal("La página del calendario no trae filas de casas (el portal cambió su diseño). Hay que revisar el lector.")
    filas = parsear_calendario(resp.text)
    if not filas:
        raise ErrorPortal("No encontré reservas en el calendario del portal (cambió el formato de los títulos). Hay que revisar el lector.")
    return filas


# ------------------------------------------------------------
# Ciclo de sincronización
# ------------------------------------------------------------
async def sincronizar(forzar: bool = False, client: httpx.AsyncClient | None = None) -> dict:
    """Lee el portal y guarda la foto. Conserva la foto anterior si algo falla o si la lectura parece rota."""
    if _estado["corriendo"]:
        return dict(_estado)
    _estado.update(corriendo=True, ultimo_intento=datetime.now(timezone.utc).isoformat())
    propio = client is None
    if propio:
        client = httpx.AsyncClient(timeout=30.0, follow_redirects=False, headers={"User-Agent": "Mozilla/5.0 (compatible; ZafiroBot/1.0)"})
    try:
        if not configurado():
            raise ErrorPortal("Faltan las variables ZAFIRO_PM_USUARIO y ZAFIRO_PM_CLAVE en Railway.", reintentable=False)
        _estado["reintentable"] = False
        filas = await leer_portal(client)
        r = ical_calendarios.normalizar_foto(filas)
        if not r["reservas"]:
            raise ErrorPortal("Ninguna casa del portal coincide con una casa del panel.")
        previa = await supabase_client.obtener_foto_calendario()
        n_previas = len((previa or {}).get("reservas") or [])
        if not forzar and n_previas >= MINIMO_PREVIO and len(r["reservas"]) < n_previas * PROPORCION_MINIMA:
            raise ErrorPortal(
                f"La lectura trae {len(r['reservas'])} reservas y la foto anterior {n_previas}: parece una lectura incompleta, "
                "no la guardé. Si es correcta, usá «Leer ahora» con forzar."
            )
        if not await supabase_client.guardar_foto_calendario(datetime.now(timezone.utc).isoformat(), r["reservas"]):
            raise ErrorPortal("Leí el portal pero no pude guardar la foto.")
        _estado.update(
            ultimo_ok=datetime.now(timezone.utc).isoformat(), ultimo_error=None, reintentable=False, filas_leidas=len(filas),
            reservas_guardadas=len(r["reservas"]), sin_equivalencia=r["sin_equivalencia"],
        )
    except ErrorPortal as e:
        _estado.update(ultimo_error=str(e), reintentable=e.reintentable)
        logger.warning(f"Lector de Zafiro PM: {e}")
    except httpx.HTTPError as e:
        _estado.update(ultimo_error=f"No se pudo conectar con el portal ({type(e).__name__}).", reintentable=True)
        logger.warning(f"Lector de Zafiro PM: fallo de red {type(e).__name__}")
    except Exception as e:  # nunca incluir credenciales en el mensaje
        _estado.update(ultimo_error=f"Error inesperado leyendo el portal ({type(e).__name__}).", reintentable=True)
        logger.error(f"Lector de Zafiro PM: error inesperado {type(e).__name__}: {e}")
    finally:
        _estado["corriendo"] = False
        if propio:
            await client.aclose()
    return dict(_estado)


def _es_vieja(capturado_en: str | None) -> bool:
    if not capturado_en:
        return True
    try:
        t = datetime.fromisoformat(str(capturado_en).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - t > timedelta(hours=MAX_EDAD_AL_ARRANCAR_H)
    except ValueError:
        return True


async def _leer_con_reintento():
    est = await sincronizar()
    if est.get("ultimo_error") and est.get("reintentable"):
        await asyncio.sleep(REINTENTO_MINUTOS * 60)
        await sincronizar()


async def _bucle():
    await asyncio.sleep(90)  # después de la primera lectura de los enlaces iCal
    try:  # al desplegar o reiniciar: si la foto está vieja (o no existe), no esperar a la próxima hora
        foto = await supabase_client.obtener_foto_calendario()
        if _es_vieja((foto or {}).get("capturado_en")):
            await _leer_con_reintento()
    except Exception as e:
        logger.error(f"Fallo en la lectura inicial de Zafiro PM: {type(e).__name__}")
    while True:
        espera = (proxima_lectura() - datetime.now(timezone.utc)).total_seconds()
        await asyncio.sleep(max(1.0, espera))
        try:
            await _leer_con_reintento()
        except Exception as e:
            logger.error(f"Fallo en el ciclo del lector de Zafiro PM: {type(e).__name__}")


def iniciar_bucle() -> None:
    """Se llama una vez al arrancar el servidor. Sin credenciales no hace nada."""
    global _tarea_bucle
    if not configurado():
        logger.info("Lector de Zafiro PM apagado: faltan ZAFIRO_PM_USUARIO y ZAFIRO_PM_CLAVE.")
        return
    if _tarea_bucle is None or _tarea_bucle.done():
        _tarea_bucle = asyncio.get_running_loop().create_task(_bucle())


# ------------------------------------------------------------
# Endpoints (X-Admin-Key)
# ------------------------------------------------------------
@router.get("/admin/zafiro-pm/estado")
async def estado(x_admin_key: str | None = Header(default=None)):
    ical_calendarios._verificar_lectura(x_admin_key)
    return {
        **_estado, "configurado": configurado(),
        "horarios": [f"{h:02d}:00" for h in horas_programadas()],
        "proxima_lectura": proxima_lectura().isoformat(),
    }


@router.post("/admin/zafiro-pm/leer")
async def leer_ahora(forzar: bool = Query(default=False), x_admin_key: str | None = Header(default=None)):
    ical_calendarios._verificar_lectura(x_admin_key)
    if not configurado():
        raise HTTPException(status_code=400, detail="Faltan las variables ZAFIRO_PM_USUARIO y ZAFIRO_PM_CLAVE en Railway.")
    if _estado["corriendo"]:
        raise HTTPException(status_code=409, detail="Ya hay una lectura en curso.")
    return {**await sincronizar(forzar=forzar), "configurado": True}

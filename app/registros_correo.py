"""Lector del correo con los registros de huéspedes (Zafiro PM -> correo de la administradora).

Cuando un huésped llena el registro, Zafiro PM manda un correo «Registro recibido · <casa> · <día>» (o «Registro corregido · …» si el huésped lo corrige, con el mismo formato) con:
casa, fechas, personas, nombre y documento de cada huésped, correo, teléfono, placa, información adicional
y contrato. Este módulo lee esos correos por IMAP (contraseña de aplicación de Gmail), extrae los datos con
reglas fijas (sin enviarlos a ningún modelo de IA) y los guarda en Supabase para mostrarlos en el panel.

Variables de Railway: ZAFIRO_CORREO_USUARIO y ZAFIRO_CORREO_CLAVE (contraseña de aplicación).
Opcionales: ZAFIRO_CORREO_HORAS (horas de Costa Rica, "7,19" por defecto), ZAFIRO_CORREO_CARPETA (INBOX por defecto; en Gmail una etiqueta es una carpeta, p. ej. "Zafiro datos"),
ZAFIRO_CORREO_REMITENTE (info@zafiropm.com), ZAFIRO_CORREO_ETIQUETA (Zafiro-procesado).

Los correos llegan cuando el huésped reserva y llena el formulario, semanas antes de la entrada, así que no se busca
por fecha de llegada del correo sino por «todavía sin la etiqueta de procesado» (búsqueda de Gmail, X-GM-RAW).
Al guardar un registro o un pago se le pone la etiqueta y se marca como leído. Los correos de Zafiro PM que no se reconocen
o no se pueden interpretar se avisan en el panel (bloque «Pendientes») y se etiquetan «Zafiro-sin-identificar» sin marcarlos como leídos.

Privacidad: solo se piden los correos del remitente y asunto de registros; se leen sin marcarlos como leídos;
el contenido nunca se escribe en los logs; los registros se borran DIAS_CONSERVAR días después de la fecha de entrada (los de huéspedes que aún no entran se conservan).
"""
import asyncio
import email
import hashlib
import imaplib
import logging
import os
import re
import unicodedata
from datetime import date, datetime, timedelta, timezone
from email import policy
from email.utils import parsedate_to_datetime

from bs4 import BeautifulSoup
from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, Field

from app import ical_calendarios, supabase_client

logger = logging.getLogger(__name__)
router = APIRouter()

ZONA_CR = timezone(timedelta(hours=-6))
DIAS_BUSQUEDA = 120  # tope hacia atrás de la búsqueda (acota la primera lectura, cuando todo está sin etiqueta)
DIAS_CONSERVAR = 7  # los registros se borran este número de días después de la fecha de entrada
HORAS_POR_DEFECTO = (7, 19)  # hora de Costa Rica: 7 am (empiezan los ingresos) y 7 pm; además se puede leer a mano desde el panel
DIAS_AVISOS = 14  # los avisos de correos sin identificar o de «falta la entrada» se muestran y se conservan este número de días
ETIQUETA_SIN_IDENTIFICAR = "Zafiro-sin-identificar"
DIAS_CONSERVAR_PAGOS = 3  # un pago pendiente se deja de mostrar este número de días después de la entrada
MAX_MENSAJES = 200  # tope de correos nuevos por lectura
MAX_BYTES_MENSAJE = 2_000_000

_estado: dict = {
    "corriendo": False, "ultimo_intento": None, "ultimo_ok": None, "ultimo_error": None,
    "mensajes_nuevos": 0, "guardados": 0, "pagos_guardados": 0, "avisos_guardados": 0, "ilegibles": 0, "aviso": None, "casas_sin_equivalencia": [],
}
_vistos: set[str] = set()  # uid de los correos ya procesados desde que arrancó el servidor
_tarea_bucle: asyncio.Task | None = None


class ErrorCorreo(Exception):
    """Error esperable al leer el correo; el mensaje se muestra tal cual en el panel."""


def _usuario() -> str:
    return (os.getenv("ZAFIRO_CORREO_USUARIO") or "").strip()


def _clave() -> str:
    return (os.getenv("ZAFIRO_CORREO_CLAVE") or "").replace(" ", "")  # Google la muestra en grupos de 4 con espacios


def _usuario_enmascarado() -> str:
    u = _usuario()
    if "@" not in u:
        return f"«{u[:1]}…» (no parece un correo)" if u else "(vacío)"
    local, dominio = u.split("@", 1)
    return f"{local[:1]}***@{dominio}"


def configurado() -> bool:
    return bool(_usuario() and _clave())


def _sin_tildes(texto: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", texto) if unicodedata.category(c) != "Mn").lower()


# ------------------------------------------------------------
# Extracción de datos del correo
# ------------------------------------------------------------
_ETQ = r"(?:Casa|Fechas|Personas|Hu[eé]sped\s*\d+|Correo|Tel[eé]fono|Placa|Informaci[oó]n adicional|Contrato)"
_RE_SOLA = re.compile(rf"^({_ETQ})$", re.I)
_RE_EN_LINEA = re.compile(rf"^({_ETQ})(?:\t+|\s*:\s+|\s{{2,}})(.+)$", re.I)
_RE_PIE = re.compile(r"^(Los documentos se borran|Este correo)", re.I)
_RE_QUIEN = re.compile(r"^(.+?)\s+(?:llen[oó]|corrigi[oó]) el registro\s*$", re.I | re.M)
_RE_QUIEN_SOLO = re.compile(r"^(?:llen[oó]|corrigi[oó]) el registro\s*$", re.I)  # el nombre viene en otro nodo (<b>Nombre</b> llenó el registro)
_RE_CORREGIDO = re.compile(r"registro\s+corregido|corrigi[oó]\s+el\s+registro", re.I)


def _normalizar_etiqueta(etiqueta: str) -> str:
    return re.sub(r"\s+", " ", _sin_tildes(etiqueta)).strip()


def extraer_pares(texto: str) -> dict[str, str]:
    """{'casa': ..., 'fechas': ..., 'huesped 1': ..., 'telefono': ...} a partir del texto del correo.
    Sirve tanto si cada dato viene como «Etiqueta<tab>valor» como si la etiqueta y el valor van en líneas separadas.
    Lo que está antes de la primera etiqueta (título) y el pie del correo se ignoran."""
    pares: dict[str, str] = {}
    actual: str | None = None
    for linea in (ln.strip() for ln in texto.replace("\r", "").split("\n")):
        if not linea:
            continue
        if _RE_PIE.match(linea):
            break
        m = _RE_EN_LINEA.match(linea)
        if m:
            actual = _normalizar_etiqueta(m.group(1))
            pares.setdefault(actual, m.group(2).strip())
            continue
        m = _RE_SOLA.match(linea)
        if m:
            actual = _normalizar_etiqueta(m.group(1))
            pares.setdefault(actual, "")
            continue
        if actual and pares.get(actual, None) is not None:
            # línea de continuación: solo se acepta si el valor de la etiqueta aún está vacío o es texto libre largo
            if pares[actual] == "" or actual == "informacion adicional":
                pares[actual] = f"{pares[actual]} {linea}".strip()
    return pares


_DIAS_SEMANA = {"lun": 0, "mar": 1, "mie": 2, "jue": 3, "vie": 4, "sab": 5, "dom": 6}
_MESES = {"ene": 1, "feb": 2, "mar": 3, "abr": 4, "may": 5, "jun": 6, "jul": 7, "ago": 8, "sep": 9, "set": 9, "oct": 10, "nov": 11, "dic": 12}
_RE_DM = re.compile(r"(?:(?P<sem>[^\W\d_]{3})[^\W\d_]*\.?,?\s+)?(?P<d>\d{1,2})\s+(?:de\s+)?(?P<m>[^\W\d_]{3})[^\W\d_]*", re.I)


def _dm(trozo: str) -> tuple[int | None, int, int] | None:
    m = _RE_DM.search(trozo)
    if not m:
        return None
    mes = _MESES.get(_sin_tildes(m.group("m")))
    if not mes:
        return None
    sem = _DIAS_SEMANA.get(_sin_tildes(m.group("sem"))) if m.group("sem") else None
    return sem, int(m.group("d")), mes


def _fecha_valida(anio: int, mes: int, dia: int) -> date | None:
    try:
        return date(anio, mes, dia)
    except ValueError:
        return None


def resolver_fechas(texto: str, referencia: date) -> tuple[str, str] | None:
    """«jue 31 dic → dom 3 ene» -> ('2026-12-31', '2027-01-03'). El correo no trae año: se deduce con el día de la semana
    (si viene) y la fecha del correo: la entrada es la fecha más cercana a `referencia` dentro de [-30, +400] días."""
    partes = re.split(r"→|->|—|–|\s-\s", texto)
    if len(partes) != 2:
        return None
    a, b = _dm(partes[0]), _dm(partes[1])
    if not a or not b:
        return None
    candidatos = []
    for anio in (referencia.year - 1, referencia.year, referencia.year + 1):
        f = _fecha_valida(anio, a[2], a[1])
        if f and (a[0] is None or f.weekday() == a[0]) and -30 <= (f - referencia).days <= 400:
            candidatos.append(f)
    if not candidatos:
        return None
    entrada = min(candidatos, key=lambda f: abs((f - referencia).days))
    for n in range(1, 91):
        f = entrada + timedelta(days=n)
        if f.month == b[2] and f.day == b[1] and (b[0] is None or f.weekday() == b[0]):
            return entrada.isoformat(), f.isoformat()
    return None


_RE_DOC = re.compile(r"^(?P<tipo>[^\W\d_][^\d]*?)\s+(?P<num>[A-Za-z0-9\-]{4,})\s*(?:\((?P<pais>[^)]*)\)|·\s*(?P<pais2>[^·]+?))?\s*$")


def parsear_huesped(texto: str) -> dict:
    """«Nombre Apellido · Cédula 100000000 (Costa Rica)» o «Nombre · Pasaporte X1234567 · Estados Unidos»
    -> {nombre, tipo_documento, documento, pais}."""
    partes = [p.strip() for p in texto.split(" · ")]
    huesped = {"nombre": partes[0], "tipo_documento": "", "documento": "", "pais": ""}
    doc = " · ".join(partes[1:]).strip()
    if doc:
        m = _RE_DOC.match(doc)
        if m:
            huesped.update(tipo_documento=m.group("tipo").strip(), documento=m.group("num"), pais=(m.group("pais") or m.group("pais2") or "").strip())
        else:
            huesped["documento"] = doc
    return huesped


def _equivalencia(casa: str) -> tuple[str, str] | None:
    buscada = _sin_tildes(casa).strip()
    for nombre, destino in ical_calendarios.EQUIVALENCIAS_ZAFIRO.items():
        if _sin_tildes(nombre).strip() == buscada:
            return destino
    return None


def _equivalencia_por_final(casa: str) -> tuple[str, str] | None:
    """Para filas ya guardadas con el nombre de la casa precedido de texto de más («Ana llenó el registro Casa Levita»):
    la equivalencia cuyo nombre es el final más largo del texto."""
    buscada = _sin_tildes(casa).strip().lower()
    mejor = None
    for nombre, destino in ical_calendarios.EQUIVALENCIAS_ZAFIRO.items():
        n = _sin_tildes(nombre).strip().lower()
        if buscada.endswith(n) and (mejor is None or len(n) > mejor[0]):
            mejor = (len(n), nombre, destino)
    return (mejor[1], mejor[2]) if mejor else None


def _candidatos_de_texto(msg) -> list[str]:
    """Versiones del texto del correo, de la más a la menos fiable: text/plain, el HTML con un texto por línea
    y el HTML con una línea por bloque (los textos en negrita dentro de una frase no parten la línea)."""
    plano = html_nodos = html_bloques = ""
    for parte in msg.walk():
        tipo = parte.get_content_type()
        if tipo not in ("text/plain", "text/html"):
            continue
        try:
            contenido = parte.get_content()
        except (LookupError, UnicodeDecodeError):
            continue
        if tipo == "text/plain" and not plano:
            plano = contenido
        elif tipo == "text/html" and not html_nodos:
            html_nodos = BeautifulSoup(contenido, "html.parser").get_text("\n")
            sopa = BeautifulSoup(contenido, "html.parser")
            for etiqueta in sopa.find_all(["p", "div", "tr", "td", "th", "h1", "h2", "h3", "h4", "li", "table", "br"]):
                etiqueta.insert_before("\n")
                etiqueta.insert_after("\n")
            html_bloques = sopa.get_text("")
    return [t for t in (plano, html_nodos, html_bloques) if t]


# Formato con secciones (HUÉSPEDES / CONTACTO / CONTRATO) en vez de etiquetas «Casa», «Fechas», «Personas»...:
#   <Nombre> llenó el registro
#   Casa Levita · sáb 2 ene → mar 5 ene · 2 adultos
#   HUÉSPEDES  ->  1 / Nombre / Pasaporte 123456789 · Estados Unidos  (uno por huésped)
#   CONTACTO   ->  Correo / Teléfono / Placa / Información adicional
#   CONTRATO   ->  ✓ Aceptado por <Nombre>
_RE_DESDE_AL_FINAL = re.compile(r"(?P<desde>(?:[^\W\d_]{3,10}\.?,?\s+)?\d{1,2}\s+(?:de\s+)?[^\W\d_]{3,10}\.?)\s*$")
_RE_NUM_SOLO = re.compile(r"^\d{1,2}[.)]?$")
_RE_NUM_Y_NOMBRE = re.compile(r"^\d{1,2}[.)]\s+(\D.*)$")


def _es_titulo(linea: str, nombre: str) -> bool:
    return _sin_tildes(linea).strip(" :") == nombre


def _pares_formato_secciones(texto: str) -> dict[str, str]:
    """Mismos pares que `extraer_pares` (casa, fechas, personas, huesped N, correo...) para el formato con secciones.
    Devuelve {} si el texto no tiene esa forma."""
    lineas = [ln.strip() for ln in texto.replace("\r", "").split("\n") if ln.strip()]
    pos = {n: next((i for i, ln in enumerate(lineas) if _es_titulo(ln, n)), None) for n in ("huespedes", "contacto", "contrato")}
    if pos["huespedes"] is None:
        return {}
    previas = lineas[: pos["huespedes"]]
    quien = max((i for i, ln in enumerate(previas) if _RE_QUIEN.match(ln) or _RE_QUIEN_SOLO.match(ln)), default=-1)
    if quien == -1:  # sin «llenó el registro»: el encabezado empieza después de la última línea que nombra el registro
        quien = max((i for i, ln in enumerate(previas) if "registro" in ln.lower()), default=-1)
    encabezado = " ".join(lineas[quien + 1: pos["huespedes"]])
    m = re.search(r"→|->", encabezado)
    if not m:
        return {}
    izq, der = encabezado[: m.start()].strip(), encabezado[m.end():].strip()
    if " · " in izq:
        casa, _, desde = izq.rpartition(" · ")
    else:
        md = _RE_DESDE_AL_FINAL.search(izq)
        casa, desde = (izq[: md.start()], md.group("desde")) if md else ("", "")
    hasta, _, personas = der.partition(" · ")
    casa, desde, hasta = casa.strip(" ·"), desde.strip(), hasta.strip()
    if not casa or not desde or not hasta:
        return {}
    pares = {"casa": casa, "fechas": f"{desde} → {hasta}", "personas": personas.strip()}

    def seccion(nombre: str) -> list[str]:
        i = pos[nombre]
        if i is None:
            return []
        siguientes = [p for p in pos.values() if p is not None and p > i]
        return lineas[i + 1: min(siguientes) if siguientes else len(lineas)]

    huespedes, actual = [], None
    for ln in seccion("huespedes"):
        if _RE_NUM_SOLO.match(ln):
            actual = []
            huespedes.append(actual)
        elif _RE_NUM_Y_NOMBRE.match(ln):
            actual = [_RE_NUM_Y_NOMBRE.match(ln).group(1)]
            huespedes.append(actual)
        elif actual is not None:
            actual.append(ln)
    for n, partes in enumerate((h for h in huespedes if h), start=1):
        pares[f"huesped {n}"] = " · ".join(partes)

    contacto = extraer_pares("\n".join(seccion("contacto")))
    for clave in ("correo", "telefono", "placa", "informacion adicional"):
        if contacto.get(clave):
            pares[clave] = contacto[clave]
    contrato = []
    for ln in seccion("contrato"):
        if _RE_PIE.match(ln):
            break
        contrato.append(ln)
    pares["contrato"] = " ".join(contrato).replace("✓", "").strip()
    return pares


def _pares_del_texto(texto: str) -> dict[str, str]:
    """Pares del correo: primero el formato con etiquetas y, si no calza, el formato con secciones."""
    pares = extraer_pares(texto)
    if pares.get("casa") and pares.get("fechas"):
        return pares
    return _pares_formato_secciones(texto)


def _texto_y_pares(msg) -> tuple[str, dict[str, str]]:
    candidatos = _candidatos_de_texto(msg)
    for candidato in candidatos:
        pares = _pares_del_texto(candidato)
        if pares.get("casa") and pares.get("fechas"):
            return candidato, pares
    return (candidatos[0] if candidatos else ""), {}


def diagnostico_formato(raw: bytes) -> str:
    """Resumen sin contenido (solo cantidades y sí/no) de por qué un correo no se pudo leer; va al log."""
    try:
        msg = email.message_from_bytes(raw, policy=policy.default)
        partes = ",".join(sorted({p.get_content_type().split("/")[-1] for p in msg.walk() if p.get_content_type() in ("text/plain", "text/html")})) or "ninguna"
        cand = _candidatos_de_texto(msg)
        texto = cand[-1] if cand else ""
        return (
            f"partes={partes}, lineas={len([ln for ln in texto.split(chr(10)) if ln.strip()])}, flecha={'→' in texto or '->' in texto}, "
            f"titulo_huespedes={any(_es_titulo(ln.strip(), 'huespedes') for ln in texto.split(chr(10)))}, "
            f"etiqueta_casa={bool(extraer_pares(texto).get('casa'))}"
        )
    except Exception as e:  # el diagnóstico nunca debe romper la lectura
        return f"sin diagnóstico ({type(e).__name__})"


def parsear_mensaje(raw: bytes) -> dict | None:
    """Convierte un correo crudo en un registro, o None si no tiene el formato esperado."""
    msg = email.message_from_bytes(raw, policy=policy.default)
    texto, pares = _texto_y_pares(msg)
    if not pares.get("casa") or not pares.get("fechas"):
        return None
    try:
        recibido = parsedate_to_datetime(str(msg["Date"])).astimezone(timezone.utc)
    except (TypeError, ValueError):
        recibido = datetime.now(timezone.utc)
    fechas = resolver_fechas(pares["fechas"], recibido.astimezone(ZONA_CR).date())
    if not fechas:
        return None
    entrada, salida = fechas
    casa = pares["casa"].strip()
    destino = _equivalencia(casa)
    property_id, unit_id = destino if destino else ("", "")
    huespedes = [
        parsear_huesped(valor) for etiqueta, valor in sorted(
            ((k, v) for k, v in pares.items() if k.startswith("huesped ") and v.strip()),
            key=lambda kv: int(re.sub(r"\D", "", kv[0]) or 0),
        )
    ]
    quien = _RE_QUIEN.search(texto)
    corregido = bool(_RE_CORREGIDO.search(str(msg["Subject"] or "")) or _RE_CORREGIDO.search(texto[:600]))
    slug = property_id or re.sub(r"[^a-z0-9]+", "-", _sin_tildes(casa)).strip("-") or "sin-casa"
    return {
        "clave": "|".join([slug, unit_id, entrada, salida]),
        "property_id": property_id, "unit_id": unit_id, "casa": casa[:120],
        "entrada": entrada, "salida": salida, "recibido_en": recibido.isoformat(),
        "datos": {
            "personas": pares.get("personas", "")[:120],
            "huespedes": huespedes[:30],
            "correo": pares.get("correo", "")[:160],
            "telefono": pares.get("telefono", "")[:60],
            "placa": pares.get("placa", "")[:40],
            "info_adicional": pares.get("informacion adicional", "")[:1000],
            "contrato": pares.get("contrato", "")[:160],
            "corregido": corregido,
            "quien_lleno": (quien.group(1).strip() if quien else (huespedes[0]["nombre"] if huespedes else ""))[:120],
        },
    }


# ------------------------------------------------------------
# Avisos «Falta el pago · <casa> · <huésped> · llega en N días»
# ------------------------------------------------------------
_RE_ASUNTO_PAGO = re.compile(
    r"^\s*Falta el pago\s*·\s*(?P<casa>.+?)\s*·\s*(?P<huesped>[^·]+?)\s*·\s*llega\s+(?P<cuando>hoy|ma[ñn]ana|en\s+\d+\s+d[ií]as?)\s*$", re.I)
_RE_FALTA = re.compile(r"^Falta\s+(?P<mon>[A-Za-z]{3}|[$₡])\s*(?P<num>\d[\d.,]*)(?:\s*[·•\-]\s*(?P<canal>.+))?$", re.I)
_RE_LLEGA = re.compile(r"Llega\s+(?P<cuando>hoy|ma[ñn]ana|en\s+\d+\s+d[ií]as?)(?:\s*\((?P<fecha>[^)]*)\))?", re.I)
_ETIQUETAS_BLOQUE = ("cobros", "una reserva", "reservas sin", "mandale", "mandá", "ver en el calendario")


def _asunto(raw: bytes) -> str:
    try:
        msg = email.message_from_bytes(raw, policy=policy.default)
        return str(msg["Subject"] or "")
    except Exception:
        return ""


def _es_aviso_de_pago(asunto: str) -> bool:
    return _sin_tildes(asunto).strip().lower().startswith("falta el pago")


def _dias_de(cuando: str) -> int:
    c = _sin_tildes(cuando).lower()
    if c.startswith("hoy"):
        return 0
    if c.startswith("manana"):
        return 1
    return int(re.sub(r"\D", "", c) or 0)


def _monto(num: str) -> float | None:
    """«679,65» -> 679.65; «1.234,50» -> 1234.5; «1,234.50» -> 1234.5."""
    n = num.strip().strip(".,")
    if not n:
        return None
    if "," in n and "." in n:
        dec = "," if n.rfind(",") > n.rfind(".") else "."
        n = n.replace("." if dec == "," else ",", "").replace(dec, ".")
    elif "," in n:
        n = n.replace(",", ".") if re.search(r",\d{1,2}$", n) else n.replace(",", "")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", n):
        n = n.replace(".", "")  # «1.234» es mil doscientos treinta y cuatro
    try:
        return round(float(n), 2)
    except ValueError:
        return None


def _moneda(m: str) -> str:
    m = m.strip().upper()
    return {"$": "USD", "₡": "CRC"}.get(m, m)


def _texto_en_lineas(msg) -> str:
    """Texto del aviso, una línea por bloque (los textos en negrita dentro de una frase no parten la línea)."""
    plano = html = ""
    for parte in msg.walk():
        tipo = parte.get_content_type()
        if tipo not in ("text/plain", "text/html"):
            continue
        try:
            contenido = parte.get_content()
        except (LookupError, UnicodeDecodeError):
            continue
        if tipo == "text/plain" and not plano:
            plano = contenido
        elif tipo == "text/html" and not html:
            sopa = BeautifulSoup(contenido, "html.parser")
            for etiqueta in sopa.find_all(["p", "div", "tr", "td", "th", "h1", "h2", "h3", "h4", "li", "table", "br"]):
                etiqueta.insert_before("\n")
                etiqueta.insert_after("\n")
            html = sopa.get_text("")
    for candidato in (plano, html):
        if candidato and re.search(r"Falta\s+\S+\s*\d", candidato):
            return candidato
    return plano or html


def _partir_casa_huesped(linea: str) -> tuple[str, str] | None:
    partes = [p.strip() for p in linea.split("·") if p.strip()]
    if len(partes) < 2:
        return None
    return " · ".join(partes[:-1]), partes[-1]


def _fecha_de_llegada(cuando: str, fecha: str | None, ref: date) -> str | None:
    if fecha:
        dm = _dm(fecha)
        if dm:
            cands = [f for anio in (ref.year - 1, ref.year, ref.year + 1)
                     if (f := _fecha_valida(anio, dm[2], dm[1])) and -2 <= (f - ref).days <= 400]
            if cands:
                return min(cands, key=lambda f: abs((f - ref).days)).isoformat()
    return (ref + timedelta(days=_dias_de(cuando))).isoformat()


def parsear_pago(raw: bytes) -> list[dict]:
    """Convierte un aviso «Falta el pago» en una lista de pagos pendientes (normalmente uno). Vacía si no se entiende."""
    msg = email.message_from_bytes(raw, policy=policy.default)
    asunto = str(msg["Subject"] or "")
    try:
        recibido = parsedate_to_datetime(str(msg["Date"])).astimezone(timezone.utc)
    except (TypeError, ValueError):
        recibido = datetime.now(timezone.utc)
    ref = recibido.astimezone(ZONA_CR).date()
    del_asunto = _RE_ASUNTO_PAGO.match(asunto)
    lineas = [re.sub(r"\s+", " ", l).strip() for l in _texto_en_lineas(msg).splitlines()]
    lineas = [l for l in lineas if l]
    bloques = []
    for i, linea in enumerate(lineas):
        f = _RE_FALTA.match(linea)
        if not f:
            continue
        cabeza = None
        for previa in reversed(lineas[max(0, i - 3):i]):
            if "·" in previa and not previa.lower().startswith(_ETIQUETAS_BLOQUE) and not _RE_FALTA.match(previa):
                cabeza = _partir_casa_huesped(previa)
                break
        llega = None
        for sig in lineas[i + 1:i + 4]:
            llega = _RE_LLEGA.search(sig)
            if llega:
                break
        bloques.append((cabeza, f, llega))
    resultado, vistos = [], set()

    def agregar(casa: str, huesped: str, cuando: str | None, fecha: str | None, monto: float | None, moneda: str, canal: str):
        if cuando is None:
            return
        entrada = _fecha_de_llegada(cuando, fecha, ref)
        if not entrada:
            return
        destino = _equivalencia(casa)
        property_id, unit_id = destino if destino else ("", "")
        slug = property_id or re.sub(r"[^a-z0-9]+", "-", _sin_tildes(casa).lower()).strip("-") or "sin-casa"
        quien = re.sub(r"[^a-z0-9]+", "-", _sin_tildes(huesped).lower()).strip("-") or "sin-nombre"
        clave = "|".join(["pago", slug, unit_id, entrada, quien])
        if clave in vistos:
            return
        vistos.add(clave)
        resultado.append({
            "clave": clave, "property_id": property_id, "unit_id": unit_id, "casa": casa[:120], "huesped": huesped[:120],
            "entrada": entrada, "monto": monto, "moneda": moneda[:8], "canal": canal[:40], "recibido_en": recibido.isoformat(),
        })

    for cabeza, f, llega in bloques:
        casa, huesped = cabeza if cabeza else ((del_asunto.group("casa"), del_asunto.group("huesped")) if del_asunto else ("", ""))
        if not casa:
            continue
        cuando = llega.group("cuando") if llega else (del_asunto.group("cuando") if del_asunto else None)
        agregar(casa.strip(), huesped.strip(), cuando, llega.group("fecha") if llega else None,
                _monto(f.group("num")), _moneda(f.group("mon")), (f.group("canal") or "").strip())
    if not resultado and del_asunto:  # el cuerpo no se entendió: al menos se avisa con lo que dice el asunto
        agregar(del_asunto.group("casa").strip(), del_asunto.group("huesped").strip(), del_asunto.group("cuando"), None, None, "", "")
    return resultado


# ------------------------------------------------------------
# Clasificación de todos los correos del remitente
# ------------------------------------------------------------
def clasificar_asunto(asunto: str) -> str:
    """registro | pago | reserva_nueva | falta_entrada | sin_identificar"""
    a = _sin_tildes(asunto).strip().lower()
    if a.startswith(("registro recibido", "registro corregido")):
        return "registro"
    if a.startswith("falta el pago"):
        return "pago"
    if a.startswith(("reserva nueva", "tenemos una nueva reserva")):
        return "reserva_nueva"  # ya llega por el calendario y el portal; solo se etiqueta
    if a.startswith("falta la entrada"):
        return "falta_entrada"  # códigos QR del condominio: no interesan en el panel, solo se etiquetan
    return "sin_identificar"


def armar_aviso(raw: bytes, tipo: str) -> dict:
    """Aviso para el panel con el asunto y la fecha del correo (nunca el cuerpo)."""
    msg = email.message_from_bytes(raw, policy=policy.default)
    asunto = re.sub(r"\s+", " ", str(msg["Subject"] or "(sin asunto)")).strip()[:200]
    try:
        recibido = parsedate_to_datetime(str(msg["Date"])).astimezone(timezone.utc)
    except (TypeError, ValueError):
        recibido = datetime.now(timezone.utc)
    base = str(msg["Message-ID"] or "") or f"{asunto}|{recibido.isoformat()}"
    return {
        "clave": "aviso|" + hashlib.sha1(base.encode("utf-8", "ignore")).hexdigest()[:20],
        "tipo": tipo, "asunto": asunto, "recibido_en": recibido.isoformat(),
    }


# ------------------------------------------------------------
# Lectura del buzón (IMAP)
# ------------------------------------------------------------
_MESES_IMAP = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def _fecha_imap(d: date) -> str:
    return f"{d.day:02d}-{_MESES_IMAP[d.month - 1]}-{d.year}"  # sin strftime: no depende del idioma del servidor


def _etiqueta() -> str:
    return (os.getenv("ZAFIRO_CORREO_ETIQUETA") or "Zafiro-procesado").strip()


def _abrir(solo_lectura: bool):
    """Conexión IMAP con la carpeta elegida ya seleccionada."""
    host = os.getenv("ZAFIRO_CORREO_HOST", "imap.gmail.com")
    carpeta = os.getenv("ZAFIRO_CORREO_CARPETA", "INBOX")
    imap = imaplib.IMAP4_SSL(host, 993, timeout=30)
    try:
        try:
            imap.login(_usuario(), _clave())
        except imaplib.IMAP4.error as e:
            detalle = re.sub(r"\s+", " ", str(e)).strip()[:160]  # respuesta de Gmail: no contiene la contraseña
            raise ErrorCorreo(f"Gmail rechazó el usuario o la contraseña de aplicación (revisá ZAFIRO_CORREO_USUARIO y ZAFIRO_CORREO_CLAVE). Respuesta de Gmail: {detalle}")
        tipo, _ = imap.select(f'"{carpeta}"', readonly=solo_lectura)
        if tipo != "OK":
            raise ErrorCorreo(f"No encontré la carpeta o etiqueta «{carpeta}» en el correo (ZAFIRO_CORREO_CARPETA).")
        return imap
    except Exception:
        try:
            imap.logout()
        except Exception:
            pass
        raise


def _consulta_gmail() -> str:
    remitente = os.getenv("ZAFIRO_CORREO_REMITENTE", "info@zafiropm.com")
    q = f'from:{remitente} -label:{_etiqueta()} -label:{ETIQUETA_SIN_IDENTIFICAR} newer_than:{DIAS_BUSQUEDA}d'
    return '"' + q.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _leer_imap(ya_vistos: set[str]) -> list[tuple[str, bytes]]:
    """Bloqueante (se ejecuta en un hilo). Devuelve [(uid, correo crudo)] de los correos de registros sin etiqueta de procesado."""
    imap = _abrir(solo_lectura=True)  # solo lectura: leer no marca nada como leído
    try:
        tipo, datos = imap.uid("SEARCH", "X-GM-RAW", _consulta_gmail())
        if tipo != "OK":
            raise ErrorCorreo("La búsqueda en el correo falló (solo funciona con Gmail).")
        uids = [u.decode() for u in (datos[0] or b"").split()]
        nuevos = [u for u in uids if u not in ya_vistos][-MAX_MENSAJES:]
        salida: list[tuple[str, bytes]] = []
        for uid in nuevos:
            tipo, partes = imap.uid("FETCH", uid, "(BODY.PEEK[])")
            if tipo == "OK" and partes and isinstance(partes[0], tuple) and len(partes[0][1]) <= MAX_BYTES_MENSAJE:
                salida.append((uid, partes[0][1]))
        return salida
    finally:
        try:
            imap.logout()
        except Exception:
            pass


def _marcar(uids: list[str], etiqueta: str, leido: bool) -> int:
    """Bloqueante. Pone `etiqueta` (y marca como leídos si `leido`) a los correos. Devuelve cuántos marcó."""
    if not uids:
        return 0
    imap = _abrir(solo_lectura=False)
    hechos = 0
    try:
        for uid in uids:
            t1, _ = imap.uid("STORE", uid, "+X-GM-LABELS", f'("{etiqueta}")')
            t2 = "OK"
            if leido:
                t2, _ = imap.uid("STORE", uid, "+FLAGS", "(\\Seen)")
            if t1 == "OK" and t2 == "OK":
                hechos += 1
        return hechos
    finally:
        try:
            imap.logout()
        except Exception:
            pass


def _marcar_procesados(uids: list[str], leido: bool = True) -> int:
    """Etiqueta de procesado; los registros y pagos además se marcan como leídos."""
    return _marcar(uids, _etiqueta(), leido)


def _marcar_sin_identificar(uids: list[str]) -> int:
    """Etiqueta «Zafiro-sin-identificar» y se dejan sin leer para que se vean en Gmail."""
    return _marcar(uids, ETIQUETA_SIN_IDENTIFICAR, False)


async def sincronizar() -> dict:
    """Lee los correos nuevos de registros y guarda sus datos. Conserva lo anterior si algo falla."""
    if _estado["corriendo"]:
        return dict(_estado)
    _estado.update(corriendo=True, ultimo_intento=datetime.now(timezone.utc).isoformat())
    try:
        if not configurado():
            raise ErrorCorreo("Faltan las variables ZAFIRO_CORREO_USUARIO y ZAFIRO_CORREO_CLAVE en Railway.")
        clave = os.getenv("ZAFIRO_CORREO_CLAVE") or ""
        nota_comillas = ", con comillas: quitalas en Railway" if clave[:1] in ('"', "'") else ""
        logger.info(
            f"Lector de correo de registros: conectando a {os.getenv('ZAFIRO_CORREO_HOST', 'imap.gmail.com')} como {_usuario_enmascarado()} "
            f"(clave de {len(_clave())} caracteres{nota_comillas}; una contraseña de aplicación tiene 16), "
            f"carpeta «{os.getenv('ZAFIRO_CORREO_CARPETA', 'INBOX')}»"
        )
        mensajes = await asyncio.to_thread(_leer_imap, set(_vistos))
        logger.info(f"Lector de correo de registros: {len(mensajes)} correo(s) nuevo(s) sin etiqueta de procesado")
        registros, pagos, avisos, ilegibles = [], [], [], 0
        silenciosos: list[str] = []  # correos conocidos que no necesitan aviso: solo se etiquetan (sin marcar como leídos)
        limite_avisos = datetime.now(timezone.utc) - timedelta(days=DIAS_AVISOS)
        for uid, raw in mensajes:
            tipo = clasificar_asunto(_asunto(raw))
            try:
                if tipo == "registro":
                    reg = parsear_mensaje(raw)
                    if reg:
                        registros.append((uid, reg))
                        continue
                elif tipo == "pago":
                    items = parsear_pago(raw)
                    if items:
                        pagos.append((uid, items))
                        continue
                elif tipo in ("reserva_nueva", "falta_entrada"):
                    silenciosos.append(uid)  # reserva nueva (ya llega por calendario y portal) y «falta la entrada» (códigos QR que no se cargan en la app): solo se etiquetan
                    continue
                if tipo in ("registro", "pago"):
                    ilegibles += 1
                    logger.warning(f"Correo de {tipo} sin formato reconocido ({diagnostico_formato(raw)})")
                    tipo = "sin_identificar"  # conocido por el asunto pero no se pudo leer: también se avisa
                avisos.append((uid, armar_aviso(raw, tipo)))
            except Exception as e:  # nunca se registra el contenido del correo
                logger.warning(f"Correo de {tipo} ilegible ({type(e).__name__})")
                ilegibles += 1
        registros.sort(key=lambda t: t[1]["recibido_en"])  # si un huésped reenvía el registro, gana el más reciente
        limite = (datetime.now(ZONA_CR).date() - timedelta(days=DIAS_CONSERVAR)).isoformat()
        guardados, a_marcar = 0, []
        for uid, reg in registros:
            if reg["entrada"] < limite or reg["property_id"] in ical_calendarios.PROPIEDADES_NO_ADMINISTRADAS:
                a_marcar.append(uid)  # no se guarda (su entrada fue hace más de 7 días o no se administra), pero se marca para no volver a leerlo
                continue
            if not await supabase_client.guardar_registro_huesped(reg):
                raise ErrorCorreo("Leí los correos pero no pude guardar los registros (¿falta crear la tabla registros_huespedes?).")
            guardados += 1
            a_marcar.append(uid)
        # Avisos de pago: si no se pueden guardar (p. ej. falta la tabla) no se bloquea lo demás y esos correos quedan sin marcar.
        limite_pagos = (datetime.now(ZONA_CR).date() - timedelta(days=DIAS_CONSERVAR_PAGOS)).isoformat()
        pagos_guardados, avisos_problema = 0, []
        no_guardados: set[str] = set()  # correos que no se pudieron guardar: se vuelven a leer en la próxima lectura
        pagos.sort(key=lambda t: t[1][0]["recibido_en"])  # si llega otro aviso del mismo pago, gana el más reciente
        for uid, items in pagos:
            ok = True
            for it in items:
                if it["entrada"] < limite_pagos:
                    continue
                if await supabase_client.guardar_pago_pendiente(it):
                    pagos_guardados += 1
                else:
                    ok = False
                    break
            if ok:
                a_marcar.append(uid)
            else:
                no_guardados.add(uid)
                avisos_problema.append("No pude guardar los pagos pendientes (¿falta crear la tabla pagos_pendientes en Supabase?).")
        # Avisos del correo sin identificar: se guardan para el panel y se etiquetan aparte.
        avisos_guardados, sin_identificar_uids = 0, []
        for uid, av in avisos:
            reciente = datetime.fromisoformat(av["recibido_en"]) >= limite_avisos
            if reciente and not await supabase_client.guardar_aviso_correo(av):
                no_guardados.add(uid)
                avisos_problema.append("No pude guardar los avisos del correo (¿falta crear la tabla avisos_correo en Supabase?).")
                continue
            avisos_guardados += 1 if reciente else 0
            sin_identificar_uids.append(uid)
        aviso = avisos_problema[0] if avisos_problema else None
        try:
            marcados = await asyncio.to_thread(_marcar_procesados, a_marcar)
            marcados_otros = await asyncio.to_thread(_marcar_procesados, silenciosos, False)
            marcados_otros += await asyncio.to_thread(_marcar_sin_identificar, sin_identificar_uids)
            total_otros = len(silenciosos) + len(sin_identificar_uids)
            if marcados < len(a_marcar) or marcados_otros < total_otros:
                aviso = f"Guardé lo leído pero solo pude marcar {marcados + marcados_otros} de {len(a_marcar) + total_otros} correos."
        except (ErrorCorreo, imaplib.IMAP4.error, OSError) as e:
            aviso = f"Guardé lo leído pero no pude marcar los correos como procesados ({type(e).__name__})."
        if aviso:
            logger.warning(f"Lector de correo de registros: {aviso}")
        _vistos.update(uid for uid, _ in mensajes if uid not in no_guardados)
        await supabase_client.borrar_registros_huespedes_antes(limite)
        await supabase_client.borrar_pagos_pendientes_antes(limite_pagos)
        await supabase_client.borrar_avisos_correo_antes((datetime.now(timezone.utc) - timedelta(days=DIAS_AVISOS)).isoformat())
        logger.info(
            f"Lector de correo de registros: {guardados} registro(s), {pagos_guardados} pago(s) pendiente(s) y {avisos_guardados} aviso(s) guardado(s), "
            f"{ilegibles} sin interpretar, {len(a_marcar)} procesado(s), {len(sin_identificar_uids)} sin identificar"
        )
        _estado.update(
            ultimo_ok=datetime.now(timezone.utc).isoformat(), ultimo_error=None, mensajes_nuevos=len(mensajes), guardados=guardados, pagos_guardados=pagos_guardados, avisos_guardados=avisos_guardados,
            ilegibles=ilegibles, aviso=aviso, casas_sin_equivalencia=sorted({r["casa"] for _, r in registros if not r["property_id"]}),
        )
    except ErrorCorreo as e:
        _estado["ultimo_error"] = str(e)
        logger.warning(f"Lector de correo de registros: {e}")
    except (imaplib.IMAP4.error, OSError) as e:
        _estado["ultimo_error"] = f"No se pudo conectar con el correo ({type(e).__name__})."
        logger.warning(f"Lector de correo de registros: fallo de conexión {type(e).__name__}")
    except Exception as e:
        _estado["ultimo_error"] = f"Error inesperado leyendo el correo ({type(e).__name__})."
        logger.error(f"Lector de correo de registros: error inesperado {type(e).__name__}")
    finally:
        _estado["corriendo"] = False
    return dict(_estado)


def horas_programadas() -> list[int]:
    """Horas del día (hora de Costa Rica) en que se lee el correo. ZAFIRO_CORREO_HORAS="7,19" por defecto."""
    horas = set()
    for trozo in os.getenv("ZAFIRO_CORREO_HORAS", "").split(","):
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


async def _bucle():
    await asyncio.sleep(120)  # deja que el arranque y las otras lecturas terminen primero
    try:  # al desplegar o reiniciar se lee una vez, para no esperar a la próxima hora
        await sincronizar()
    except Exception as e:
        logger.error(f"Fallo en la lectura inicial del correo: {type(e).__name__}")
    while True:
        espera = (proxima_lectura() - datetime.now(timezone.utc)).total_seconds()
        await asyncio.sleep(max(1.0, espera))
        try:
            await sincronizar()
        except Exception as e:
            logger.error(f"Fallo en el ciclo del lector de correo: {type(e).__name__}")


def iniciar_bucle() -> None:
    """Se llama una vez al arrancar el servidor. Sin credenciales no hace nada."""
    global _tarea_bucle
    if not configurado():
        logger.info("Lector de correo de registros apagado: faltan ZAFIRO_CORREO_USUARIO y ZAFIRO_CORREO_CLAVE.")
        return
    if _tarea_bucle is None or _tarea_bucle.done():
        _tarea_bucle = asyncio.get_running_loop().create_task(_bucle())


# ------------------------------------------------------------
# Endpoints (X-Admin-Key)
# ------------------------------------------------------------
@router.get("/admin/registros")
async def listar_registros(
    desde: str = Query(..., description="YYYY-MM-DD"),
    dias: int = Query(14, ge=1, le=60),
    x_admin_key: str | None = Header(default=None),
):
    """Registros de huéspedes cuya entrada cae en [desde, desde+dias)."""
    ical_calendarios._verificar_lectura(x_admin_key)
    try:
        inicio = date.fromisoformat(desde)
    except ValueError:
        raise HTTPException(status_code=400, detail="'desde' debe ser YYYY-MM-DD.")
    filas = await supabase_client.listar_registros_huespedes(inicio.isoformat(), (inicio + timedelta(days=dias)).isoformat())
    if filas is None:
        raise HTTPException(status_code=502, detail="No se pudieron leer los registros (¿falta crear la tabla registros_huespedes en Supabase?).")
    # Si una corrección cambió la fecha de salida quedan dos filas con la misma entrada: se muestra solo la más reciente.
    ultimos: dict[tuple, dict] = {}
    otros = []
    for f in filas:
        if not f.get("property_id"):
            rescate = _equivalencia_por_final(f.get("casa") or "")
            if rescate:  # registro guardado antes de corregir el lector: se completa al mostrarlo
                f = {**f, "casa": rescate[0], "property_id": rescate[1][0], "unit_id": rescate[1][1]}
        if not f.get("property_id"):
            otros.append(f)
            continue
        k = (f.get("property_id"), f.get("unit_id"), f.get("entrada"))
        if k not in ultimos or str(f.get("recibido_en") or "") > str(ultimos[k].get("recibido_en") or ""):
            ultimos[k] = f
    return {"registros": otros + list(ultimos.values())}


@router.get("/admin/registros/estado")
async def estado(x_admin_key: str | None = Header(default=None)):
    ical_calendarios._verificar_lectura(x_admin_key)
    return {**_estado, "configurado": configurado(), "horarios": horas_programadas(), "proxima_lectura": proxima_lectura().isoformat()}


@router.post("/admin/registros/leer")
async def leer_ahora(x_admin_key: str | None = Header(default=None)):
    ical_calendarios._verificar_lectura(x_admin_key)
    if not configurado():
        raise HTTPException(status_code=400, detail="Faltan las variables ZAFIRO_CORREO_USUARIO y ZAFIRO_CORREO_CLAVE en Railway.")
    if _estado["corriendo"]:
        raise HTTPException(status_code=409, detail="Ya hay una lectura en curso.")
    return {**await sincronizar(), "configurado": True}


@router.get("/admin/pendientes")
async def listar_pendientes(x_admin_key: str | None = Header(default=None)):
    """Pagos pendientes y avisos del correo sin identificar (los de «falta la entrada» ya no se muestran)."""
    ical_calendarios._verificar_lectura(x_admin_key)
    hoy = datetime.now(ZONA_CR).date()
    pagos = await supabase_client.listar_pagos_pendientes((hoy - timedelta(days=DIAS_CONSERVAR_PAGOS)).isoformat())
    if pagos is None:
        raise HTTPException(status_code=502, detail="No se pudieron leer los pagos pendientes (¿falta crear la tabla pagos_pendientes en Supabase?).")
    avisos = await supabase_client.listar_avisos_correo((datetime.now(timezone.utc) - timedelta(days=DIAS_AVISOS)).isoformat())
    avisos_leidos = avisos is not None
    avisos = [a for a in (avisos or []) if a.get("tipo") != "falta_entrada"]  # los guardados antes de este cambio también se ocultan
    return {"pagos": pagos, "avisos": avisos, "avisos_disponibles": avisos_leidos}


class DescartarPendiente(BaseModel):
    clave: str = Field(min_length=1, max_length=300)


@router.post("/admin/pendientes/descartar")
async def descartar_pendiente(datos: DescartarPendiente, x_admin_key: str | None = Header(default=None)):
    """«Ya pagó» / «Visto»: quita el pendiente de la lista. Si Zafiro PM vuelve a avisar del pago, reaparece."""
    ical_calendarios._verificar_lectura(x_admin_key)
    if datos.clave.startswith("pago|"):
        ok = await supabase_client.borrar_pago_pendiente(datos.clave)
    elif datos.clave.startswith("aviso|"):
        ok = await supabase_client.borrar_aviso_correo(datos.clave)
    else:
        raise HTTPException(status_code=400, detail="Clave inválida.")
    if not ok:
        raise HTTPException(status_code=502, detail="No se pudo quitar el pendiente.")
    return {"ok": True}

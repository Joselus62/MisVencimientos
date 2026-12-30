import email
import imaplib
import io
import os
import re
from datetime import date
from email.header import decode_header
from typing import Optional, Tuple

from dotenv import load_dotenv
from pypdf import PdfReader

load_dotenv()

# Servidores IMAP conocidos para autodetección
SERVIDORES_IMAP = {
    "gmail.com": ("imap.gmail.com", 993),
    "googlemail.com": ("imap.gmail.com", 993),
    "outlook.com": ("outlook.office365.com", 993),
    "hotmail.com": ("outlook.office365.com", 993),
    "live.com": ("outlook.office365.com", 993),
    "msn.com": ("outlook.office365.com", 993),
    "yahoo.com": ("imap.mail.yahoo.com", 993),
    "yahoo.com.ar": ("imap.mail.yahoo.com", 993),
    "ymail.com": ("imap.mail.yahoo.com", 993),
    "icloud.com": ("imap.mail.me.com", 993),
    "me.com": ("imap.mail.me.com", 993),
    "mac.com": ("imap.mail.me.com", 993),
    "arnet.com.ar": ("imap.arnet.com.ar", 993),
    "speedy.com.ar": ("imap.speedy.com.ar", 993),
    "fibertel.com.ar": ("imap.fibertel.com.ar", 993),
}


def obtener_configuracion_imap(correo_usuario: str) -> Tuple[Optional[str], int]:
    """
    Determina el host y puerto IMAP:
    1. Si EMAIL_IMAP_HOST está definido en .env, usa ese.
    2. Si no, lo autodetecta según el dominio del correo.
    3. Como último recurso para correos corporativos, intenta mail.<dominio>.
    """
    host_manual = os.getenv("EMAIL_IMAP_HOST", "").strip()
    puerto_manual = os.getenv("EMAIL_IMAP_PORT", "993").strip()

    try:
        puerto = int(puerto_manual) if puerto_manual else 993
    except ValueError:
        puerto = 993

    if host_manual:
        return host_manual, puerto

    if "@" not in correo_usuario:
        return None, puerto

    dominio = correo_usuario.split("@", 1)[1].lower().strip()
    if dominio in SERVIDORES_IMAP:
        return SERVIDORES_IMAP[dominio]

    # Intento estándar para dominios propios / corporativos
    return f"mail.{dominio}", puerto


def _decodificar_texto(valor: Optional[str]) -> str:
    if not valor:
        return ""
    partes = decode_header(valor)
    resultado = []
    for texto, encoding in partes:
        if isinstance(texto, bytes):
            resultado.append(texto.decode(encoding or "utf-8", errors="ignore"))
        else:
            resultado.append(texto)
    return "".join(resultado)


def _limpiar_html(html: str) -> str:
    sin_scripts = re.sub(r"<(script|style).*?>.*?</\1>", " ", html, flags=re.S | re.I)
    sin_tags = re.sub(r"<[^>]+>", " ", sin_scripts)
    return re.sub(r"\s+", " ", sin_tags).strip()


def _extraer_texto_pdf(datos_pdf: bytes) -> str:
    try:
        reader = PdfReader(io.BytesIO(datos_pdf))
        textos = [page.extract_text() or "" for page in reader.pages[:4]]
        return "\n".join(textos)
    except Exception:
        return ""


def _extraer_texto_mensaje(msg: email.message.Message) -> str:
    partes_texto = []

    if msg.is_multipart():
        for part in msg.walk():
            content_type = part.get_content_type()
            disposition = str(part.get("Content-Disposition") or "")
            filename = _decodificar_texto(part.get_filename())

            if content_type == "text/plain" and "attachment" not in disposition:
                payload = part.get_payload(decode=True)
                if payload:
                    partes_texto.append(payload.decode("utf-8", errors="ignore"))

            elif content_type == "text/html" and "attachment" not in disposition:
                payload = part.get_payload(decode=True)
                if payload:
                    html = payload.decode("utf-8", errors="ignore")
                    partes_texto.append(_limpiar_html(html))

            elif content_type == "application/pdf" or filename.lower().endswith(".pdf"):
                payload = part.get_payload(decode=True)
                if payload:
                    partes_texto.append(_extraer_texto_pdf(payload))
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            contenido = payload.decode("utf-8", errors="ignore")
            if msg.get_content_type() == "text/html":
                partes_texto.append(_limpiar_html(contenido))
            else:
                partes_texto.append(contenido)

    return "\n".join(partes_texto)


def _normalizar_fecha(dia: str, mes: str, anio: str) -> Optional[str]:
    if len(anio) == 2:
        anio = "20" + anio
    try:
        d = date(int(anio), int(mes), int(dia))
        return d.isoformat()
    except ValueError:
        return None


def extraer_fecha_vencimiento(texto: str) -> Optional[str]:
    patrones_contexto = [
        r"(?:1(?:er|°)?\s*)?(?:fecha\s+de\s+)?(?:vencimiento|vto\.?|vence)(?:\s+el)?[:\s\-]*(\d{1,2})[\/\-](\d{1,2})[\/\-](\d{2,4})",
        r"pagar\s+hasta[:\s\-]*(\d{1,2})[\/\-](\d{1,2})[\/\-](\d{2,4})",
    ]
    for patron in patrones_contexto:
        m = re.search(patron, texto, flags=re.IGNORECASE)
        if m:
            fecha_iso = _normalizar_fecha(*m.groups())
            if fecha_iso:
                return fecha_iso
    return None


def extraer_monto_total(texto: str) -> Optional[float]:
    patron = r"(?:total\s+a\s+pagar|importe\s+total|saldo\s+en\s+pesos|total\s+factura|total)[:\s\$]*([\d\.,]{3,15})"
    m = re.search(patron, texto, flags=re.IGNORECASE)
    if not m:
        return None

    bruto = m.group(1).strip()
    try:
        if "," in bruto and "." in bruto:
            if bruto.rfind(",") > bruto.rfind("."):
                limpio = bruto.replace(".", "").replace(",", ".")
            else:
                limpio = bruto.replace(",", "")
        elif "," in bruto:
            limpio = bruto.replace(",", ".")
        else:
            limpio = bruto
        valor = float(limpio)
        return round(valor, 2) if valor > 0 else None
    except ValueError:
        return None


def buscar_ultimo_vencimiento_por_remitente(remitente: str) -> Tuple[Optional[str], Optional[float], str]:
    """
    Se conecta por IMAP al servidor de correo del usuario (autodetectado o configurado en .env),
    busca los últimos correos de `remitente` y devuelve:
    (fecha_vencimiento_iso, monto, detalle_mensaje)
    """
    # Compatibilidad con nombres viejos (GMAIL_*) por si el usuario aún no renombró su .env
    user = (os.getenv("EMAIL_USER") or os.getenv("GMAIL_USER") or "").strip()
    password = (os.getenv("EMAIL_PASSWORD") or os.getenv("GMAIL_APP_PASSWORD") or "").replace(" ", "").strip()

    if not user or not password:
        return None, None, "Faltan EMAIL_USER o EMAIL_PASSWORD en el archivo .env"

    imap_host, imap_port = obtener_configuracion_imap(user)
    if not imap_host:
        return None, None, "No se pudo determinar el servidor IMAP. Definí EMAIL_IMAP_HOST en .env"

    mail = None
    try:
        mail = imaplib.IMAP4_SSL(imap_host, imap_port)
        mail.login(user, password)
        mail.select("INBOX")

        status, data = mail.search(None, "FROM", f'"{remitente}"')
        if status != "OK" or not data or not data[0]:
            return None, None, f"No se encontraron correos de {remitente}"

        ids = data[0].split()
        for msg_id in reversed(ids[-3:]):
            status, msg_data = mail.fetch(msg_id, "(RFC822)")
            if status != "OK" or not msg_data or not msg_data[0]:
                continue

            raw = msg_data[0][1]
            msg = email.message_from_bytes(raw)
            asunto = _decodificar_texto(msg.get("Subject"))
            texto = _extraer_texto_mensaje(msg)

            fecha_iso = extraer_fecha_vencimiento(texto)
            monto = extraer_monto_total(texto)

            if fecha_iso:
                return fecha_iso, monto, f"Leído de: '{asunto}'"

        return None, None, "Se hallaron correos, pero no se detectó una fecha de vencimiento clara."

    except imaplib.IMAP4.error as e:
        return None, None, f"Error de autenticación en {imap_host}: {e}"
    except Exception as e:
        return None, None, f"Error al conectar con {imap_host}:{imap_port} -> {e}"
    finally:
        if mail is not None:
            try:
                mail.logout()
            except Exception:
                pass
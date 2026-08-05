"""
Bot de Telegram: fotografías un ticket -> Gemini extrae los datos ->
se añade una fila nueva en tu Google Sheets.

Variables de entorno necesarias (se configuran en Render, NO se escriben aquí):
    TELEGRAM_BOT_TOKEN       -> token de tu bot de @BotFather
    GEMINI_API_KEY           -> API key gratuita de Google AI Studio
    GOOGLE_SHEET_ID          -> el ID que aparece en la URL de tu hoja
    GOOGLE_CREDENTIALS_JSON  -> el JSON COMPLETO de la cuenta de servicio de Google
    GEMINI_MODEL (opcional)  -> por defecto "gemini-2.5-flash"
    ALLOWED_USER_IDS (opc.)  -> tu ID de Telegram. Si se rellena, SOLO ese/esos
                                usuarios podrán usar el bot. Varios separados por
                                comas. Si se deja vacío, cualquiera puede usarlo.
    PORT (lo pone Render)    -> puerto del mini-servidor web
"""

import os
import json
import logging
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

import telebot
import gspread
from flask import Flask
from google import genai
from google.genai import types

# --------------------------------------------------------------------------- #
# Configuración y registro de eventos (logs)
# --------------------------------------------------------------------------- #
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("bot-tickets")

REQUERIDAS = [
    "TELEGRAM_BOT_TOKEN",
    "GEMINI_API_KEY",
    "GOOGLE_SHEET_ID",
    "GOOGLE_CREDENTIALS_JSON",
]
faltan = [v for v in REQUERIDAS if not os.environ.get(v)]
if faltan:
    raise SystemExit("Faltan estas variables de entorno: " + ", ".join(faltan))

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
GOOGLE_SHEET_ID = os.environ["GOOGLE_SHEET_ID"]
GOOGLE_CREDENTIALS_JSON = os.environ["GOOGLE_CREDENTIALS_JSON"]
# Modelo GRATUITO y estable por defecto. Puedes subir a "gemini-3.5-flash"
# si quieres el más nuevo (ver instrucciones).
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
PORT = int(os.environ.get("PORT", "10000"))


def _ids_autorizados():
    """Lee ALLOWED_USER_IDS. Devuelve un set de IDs, o None si no se configuró."""
    valor = os.environ.get("ALLOWED_USER_IDS", "").strip()
    if not valor:
        return None  # None = el bot es abierto a cualquiera
    ids = set()
    for parte in valor.replace(";", ",").split(","):
        parte = parte.strip()
        if parte.isdigit():
            ids.add(int(parte))
    return ids


IDS_AUTORIZADOS = _ids_autorizados()


def autorizado(message) -> bool:
    """True si el usuario puede usar el bot."""
    if IDS_AUTORIZADOS is None:
        return True
    return message.from_user is not None and message.from_user.id in IDS_AUTORIZADOS

# Categorías cerradas para que la IA elija siempre una de la lista.
CATEGORIAS = [
    "Alimentación", "Restaurante", "Transporte", "Combustible",
    "Salud", "Ocio", "Hogar", "Ropa", "Tecnología", "Servicios", "Otros",
]

PROMPT = f"""Eres un asistente experto en leer tickets, recibos y facturas de compra.
Lee la imagen con MUCHO cuidado, fijándote bien en cada cifra, y devuelve
EXCLUSIVAMENTE un objeto JSON válido, sin texto adicional ni marcas de código.
Usa exactamente estas claves:

- "fecha": fecha del ticket en formato DD/MM/AA (ejemplo: 05/08/26). Si no aparece, usa "".
- "establecimiento": nombre del comercio. Si no aparece, usa "Desconocido".
- "base": base imponible (importe SIN IVA) como número con punto decimal (ej. 16.63).
  Si el ticket no la desglosa, usa "".
- "iva": importe del IVA en euros como número con punto decimal (ej. 3.49).
  Si el ticket no lo desglosa, usa "".
- "total": importe TOTAL final realmente pagado, como número con punto decimal
  (ej. 20.12). Es la cifra grande etiquetada como TOTAL o TOTAL A PAGAR, NO un
  subtotal ni una línea intermedia. Sin símbolo de moneda ni separador de miles.
- "categoria": UNA sola de estas opciones: {", ".join(CATEGORIAS)}.

Comprueba que los dígitos del total coinciden exactamente con los de la imagen.
Si la imagen no es un ticket, devuelve los textos vacíos, los números en ""
y categoria "Otros"."""

# --------------------------------------------------------------------------- #
# Clientes (Telegram, Gemini y Google Sheets)
# --------------------------------------------------------------------------- #
bot = telebot.TeleBot(TELEGRAM_BOT_TOKEN)
gemini = genai.Client(api_key=GEMINI_API_KEY)

credenciales = json.loads(GOOGLE_CREDENTIALS_JSON)
gc = gspread.service_account_from_dict(credenciales)
hoja = gc.open_by_key(GOOGLE_SHEET_ID).sheet1


def asegurar_cabeceras() -> None:
    """Si la hoja está vacía, escribe una fila de títulos."""
    try:
        if not hoja.get_all_values():
            hoja.append_row(
                ["Registrado", "Fecha", "Establecimiento",
                 "Base imponible", "IVA", "Total", "Categoría"]
            )
            log.info("Cabeceras creadas en la hoja.")
    except Exception:
        log.warning("No se pudieron comprobar/crear las cabeceras.")


# --------------------------------------------------------------------------- #
# Lógica principal
# --------------------------------------------------------------------------- #
def _texto_a_json(texto: str) -> dict:
    """Convierte la respuesta del modelo en un dict de forma muy tolerante:
    ignora ``` y parsea solo el primer objeto JSON, descartando cualquier
    texto o contenido que venga después."""
    t = (texto or "").strip()
    if t.startswith("```"):
        t = t.strip("`").strip()
        if t[:4].lower() == "json":
            t = t[4:].strip()
    inicio = t.find("{")
    if inicio != -1:
        t = t[inicio:]
    # raw_decode lee el primer objeto {...} completo y para ahí, aunque
    # después haya más texto u otro objeto. Así evitamos el "Extra data".
    obj, _fin = json.JSONDecoder().raw_decode(t)
    return obj


def extraer_datos(imagen: bytes, mime_type: str) -> dict:
    """Envía la imagen a Gemini y devuelve los datos estructurados."""
    respuesta = gemini.models.generate_content(
        model=GEMINI_MODEL,
        contents=[
            PROMPT,
            types.Part.from_bytes(data=imagen, mime_type=mime_type),
        ],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.0,
        ),
    )
    return _texto_a_json(respuesta.text)


def importe_a_numero(valor):
    """Convierte el importe a un número real (float) para que la hoja lo trate
    como cantidad y NO como fecha o texto. Devuelve "" si no se puede."""
    if valor is None:
        return ""
    s = str(valor).strip().replace("€", "").replace("EUR", "").replace(" ", "")
    if not s:
        return ""
    # Normalizar separadores a formato con punto decimal para poder convertir.
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")   # 1.234,56 -> 1234.56
        else:
            s = s.replace(",", "")                       # 1,234.56 -> 1234.56
    elif "," in s:
        s = s.replace(",", ".")                          # 11,10 -> 11.10
    try:
        return round(float(s), 2)
    except ValueError:
        return ""


def guardar_en_sheet(datos: dict) -> None:
    """Añade una fila nueva con los datos del ticket."""
    ahora = datetime.now(ZoneInfo("Europe/Madrid")).strftime("%d/%m/%y %H:%M")
    fila = [
        ahora,
        str(datos.get("fecha", "")),                 # texto literal, ej. 05/08/26
        str(datos.get("establecimiento", "")),
        importe_a_numero(datos.get("base", "")),      # número real
        importe_a_numero(datos.get("iva", "")),       # número real
        importe_a_numero(datos.get("total", "")),     # número real
        str(datos.get("categoria", "")),
    ]
    # RAW: los números se guardan como números (se pueden sumar) y la fecha se
    # guarda tal cual la escribimos (05/08/26), sin que la hoja la reinterprete.
    hoja.append_row(fila, value_input_option="RAW")


def procesar_imagen(message, file_id: str, mime_type: str) -> None:
    aviso = bot.reply_to(message, "🔎 Analizando el ticket, dame un segundo...")
    try:
        info = bot.get_file(file_id)
        imagen = bot.download_file(info.file_path)

        datos = extraer_datos(imagen, mime_type)
        guardar_en_sheet(datos)

        resumen = (
            "✅ *Ticket registrado*\n"
            f"📅 Fecha: {datos.get('fecha') or '—'}\n"
            f"🏪 Establecimiento: {datos.get('establecimiento') or '—'}\n"
            f"🧾 Base: {datos.get('base') or '—'}\n"
            f"➕ IVA: {datos.get('iva') or '—'}\n"
            f"💶 Total: {datos.get('total') or '—'}\n"
            f"🏷️ Categoría: {datos.get('categoria') or '—'}"
        )
        bot.edit_message_text(
            resumen, message.chat.id, aviso.message_id, parse_mode="Markdown"
        )
    except Exception as e:
        log.exception("Error procesando el ticket")
        bot.edit_message_text(
            f"❌ No he podido procesar el ticket.\nDetalle: {e}",
            message.chat.id,
            aviso.message_id,
        )


# --------------------------------------------------------------------------- #
# Manejadores de mensajes de Telegram
# --------------------------------------------------------------------------- #
@bot.message_handler(commands=["start", "help"])
def cmd_start(message):
    if not autorizado(message):
        bot.reply_to(message, "⛔ No tienes permiso para usar este bot.")
        log.warning("Acceso denegado a user_id=%s", getattr(message.from_user, "id", "?"))
        return
    bot.reply_to(
        message,
        "¡Hola! 👋\n\nEnvíame la *foto de un ticket* y lo registraré "
        "automáticamente en tu Google Sheets.\n\nPuedes mandarla como foto "
        "normal o como archivo de imagen.",
        parse_mode="Markdown",
    )


@bot.message_handler(content_types=["photo"])
def handle_photo(message):
    if not autorizado(message):
        bot.reply_to(message, "⛔ No tienes permiso para usar este bot.")
        log.warning("Acceso denegado a user_id=%s", getattr(message.from_user, "id", "?"))
        return
    # message.photo trae varias resoluciones; [-1] es la de mayor calidad.
    procesar_imagen(message, message.photo[-1].file_id, "image/jpeg")


@bot.message_handler(content_types=["document"])
def handle_document(message):
    if not autorizado(message):
        bot.reply_to(message, "⛔ No tienes permiso para usar este bot.")
        log.warning("Acceso denegado a user_id=%s", getattr(message.from_user, "id", "?"))
        return
    doc = message.document
    if doc.mime_type and doc.mime_type.startswith("image/"):
        procesar_imagen(message, doc.file_id, doc.mime_type)
    else:
        bot.reply_to(message, "Envíame una *imagen* del ticket. 🙂", parse_mode="Markdown")


@bot.message_handler(func=lambda m: True)
def cualquier_otra_cosa(message):
    if not autorizado(message):
        return  # ignoramos en silencio a los no autorizados
    bot.reply_to(message, "Mándame la foto de un ticket y me encargo del resto. 📸")


# --------------------------------------------------------------------------- #
# Mini-servidor web (mantiene vivo el servicio en Render y sirve de "ping")
# --------------------------------------------------------------------------- #
VERSION = "v7 (JSON blindado)"

web = Flask(__name__)


@web.route("/")
def home():
    return f"Bot de tickets activo ✅ — {VERSION}", 200


def arrancar_web():
    web.run(host="0.0.0.0", port=PORT, debug=False)


# --------------------------------------------------------------------------- #
# Arranque
# --------------------------------------------------------------------------- #
if __name__ == "__main__":
    asegurar_cabeceras()
    # El servidor web va en un hilo secundario; el bot en el principal.
    threading.Thread(target=arrancar_web, daemon=True).start()
    # Borra cualquier webhook activo para evitar el error 409 (webhook vs polling).
    bot.remove_webhook()
    log.info("Bot iniciado %s. Esperando tickets... (modelo: %s)", VERSION, GEMINI_MODEL)
    # skip_pending=False -> si el servicio se durmió, procesa los tickets
    # que llegaron mientras tanto en cuanto vuelve a estar despierto.
    bot.infinity_polling(skip_pending=False, timeout=30)

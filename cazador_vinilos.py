import os
import sys
import json
import html
import re
import time
import requests

try:
    # curl_cffi imita la huella TLS de Chrome; Vinted (y a veces Wallapop) bloquean requests a secas
    from curl_cffi import requests as cffi_requests
except ImportError:
    cffi_requests = None

TELEGRAM_TOKEN = (os.environ.get("TELEGRAM_TOKEN") or "").strip()
TELEGRAM_CHAT_ID = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
# Varios usuarios con el mismo bot: secret TELEGRAM_USUARIOS = "chat_id:nombre,chat_id:nombre"
# (el primero es quien administra). Si no existe, se usa TELEGRAM_CHAT_ID con el nombre
# de NOMBRE_PRINCIPAL. Cada usuario tiene su lista en listas/<nombre>.json y su memoria
# de anuncios avisados en vistos/<nombre>.json.
TELEGRAM_USUARIOS = (os.environ.get("TELEGRAM_USUARIOS") or "").strip()
NOMBRE_PRINCIPAL = (os.environ.get("NOMBRE_PRINCIPAL") or "xandru").strip()
DISCOGS_TOKEN = (os.environ.get("DISCOGS_TOKEN") or "").strip()  # opcional
# Servicio de Cloudflare (el mismo que contesta en Telegram). Si Wallapop rechaza
# las peticiones que salen de GitHub, se le pide a él que haga la búsqueda.
WORKER_URL = (os.environ.get("WORKER_URL") or "").strip().rstrip("/")
CLAVE_WEBHOOK = (os.environ.get("CLAVE_WEBHOOK") or "").strip()

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

CARPETA_LISTAS = "listas"
CARPETA_VISTOS = "vistos"
CARPETA_RESULTADOS = "resultados"   # lo que hay ahora mismo a la venta dentro de tu límite
DIAS_MEMORIA = 60          # se olvidan los anuncios pasados estos días
MAX_AVISOS_POR_WEB = 3     # máximo de anuncios nuevos por disco y web en cada pasada

# Gran chollo: precio igual o inferior a este porcentaje del límite (0.6 = 60 %).
# Se puede cambiar por disco en discos.json con "gran_chollo": 12 (euros).
UMBRAL_GRAN_CHOLLO = float(os.environ.get("UMBRAL_GRAN_CHOLLO") or 0.6)
# Los avisos normales llegan sin sonido; los grandes chollos, con sonido.
AVISOS_NORMALES_SILENCIOSOS = os.environ.get("AVISOS_NORMALES_SILENCIOSOS", "1") == "1"
# Pasada "solo memorizar": apunta como vistos los anuncios que hay ahora, sin avisar.
# Sirve para no recibir otra vez una tanda entera de avisos (Actions → Run workflow → sin_avisos).
SIN_AVISOS = os.environ.get("SIN_AVISOS") == "1"

# Modo ahorro: si compras algo, el resto del mes solo te avisa de grandes chollos.
MODO_AHORRO = os.environ.get("MODO_AHORRO", "1") == "1"
_MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
          "septiembre", "octubre", "noviembre", "diciembre"]


def hoy():
    """Fecha de hoy en hora de Madrid (GitHub trabaja en UTC)."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("Europe/Madrid")).date()


def ahora_madrid():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("Europe/Madrid"))


def compras_del_mes(discos):
    mes = hoy().strftime("%Y-%m")
    return [d for d in discos if str(d.get("comprado", "")).startswith(mes)]


def aviso_modo_ahorro():
    h = hoy()
    siguiente = _MESES[h.month % 12]
    return (f"\n🧘 <b>Modo ahorro</b> hasta el 1 de {siguiente}: "
            "solo te avisaré de los grandes chollos.")


# Contadores para el resumen final
stats = {"ok": 0, "fallos_telegram": 0, "errores_web": {}}


def sin_secretos(texto):
    """Quita los tokens de cualquier texto que vaya al log (el log es público
    si el repositorio lo es). GitHub ya los oculta, pero así no dependemos de ello."""
    texto = str(texto)
    secretos = [TELEGRAM_TOKEN, DISCOGS_TOKEN, TELEGRAM_CHAT_ID, CLAVE_WEBHOOK, WORKER_URL]
    secretos += [p.split(":")[0].strip() for p in TELEGRAM_USUARIOS.split(",") if ":" in p]
    for secreto in secretos:
        if secreto:
            texto = texto.replace(secreto, "***")
    return texto


def cargar_usuarios():
    """Lista de usuarios [{'chat', 'nombre', 'lista', 'vistos'}]; el primero administra."""
    pares = []
    for parte in TELEGRAM_USUARIOS.split(","):
        if ":" in parte:
            chat, nombre = (x.strip() for x in parte.rsplit(":", 1))
            if chat and nombre:
                pares.append((chat, nombre))
    if not pares and TELEGRAM_CHAT_ID:
        pares = [(TELEGRAM_CHAT_ID, NOMBRE_PRINCIPAL)]
    usuarios = []
    for chat, nombre in pares:
        limpio = re.sub(r"[^a-z0-9_-]+", "-", _normalizar_nombre(nombre)).strip("-") or f"usuario{len(usuarios) + 1}"
        usuarios.append({"chat": chat, "nombre": limpio,
                         "lista": os.path.join(CARPETA_LISTAS, f"{limpio}.json"),
                         "vistos": os.path.join(CARPETA_VISTOS, f"{limpio}.json"),
                         "resultados": os.path.join(CARPETA_RESULTADOS, f"{limpio}.json")})
    return usuarios


def _normalizar_nombre(texto):
    import unicodedata
    return unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode().lower()


def migrar_archivos_antiguos(usuarios):
    """La versión de un solo usuario guardaba discos.json y vistos.json en la raíz.
    Se pasan, una sola vez, a la carpeta del usuario principal."""
    if not usuarios:
        return
    principal = usuarios[0]
    for viejo, nuevo in (("discos.json", principal["lista"]), ("vistos.json", principal["vistos"])):
        if os.path.exists(viejo) and not os.path.exists(nuevo):
            os.makedirs(os.path.dirname(nuevo), exist_ok=True)
            os.replace(viejo, nuevo)
            print(f"📦 {viejo} trasladado a {nuevo}")


def registrar_error(web, detalle):
    detalle = sin_secretos(detalle)
    stats["errores_web"].setdefault(web, []).append(detalle)
    print(f"⚠️  [{web}] {detalle}")


def cargar_lista_discos(filename):
    """Devuelve la lista (puede estar vacía) o None si el archivo está mal escrito."""
    try:
        with open(filename, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"Error al cargar {filename}: {e}")
        return None


# ---------------------------------------------------------------- Memoria

def cargar_vistos(archivo):
    try:
        with open(archivo, "r", encoding="utf-8") as f:
            vistos = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        vistos = {}
    limite = time.time() - DIAS_MEMORIA * 86400
    return {k: v for k, v in vistos.items() if v.get("ts", 0) >= limite}


def guardar_vistos(vistos, archivo):
    os.makedirs(os.path.dirname(archivo) or ".", exist_ok=True)
    with open(archivo, "w", encoding="utf-8") as f:
        json.dump(vistos, f, ensure_ascii=False, indent=1, sort_keys=True)


def es_nuevo(vistos, res):
    """Nuevo = no avisado nunca, o ha bajado de precio desde el último aviso."""
    previo = vistos.get(res["link"])
    return previo is None or res["precio"] < previo.get("precio", 0)


# ---------------------------------------------------------------- Telegram

_chat_actual = {"id": None}   # a quién se responde mientras se procesan sus órdenes


def enviar_telegram(mensaje, silencioso=False, responder_a=None, chat=None):
    """Envía en HTML (más robusto que Markdown: un '_' o '*' en el título
    de un anuncio ya no rompe el mensaje). Con silencioso=True el mensaje
    llega sin sonido ni vibración."""
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    if chat is None:
        chat = _chat_actual["id"] or (cargar_usuarios() or [{"chat": TELEGRAM_CHAT_ID}])[0]["chat"]
    payload = {
        "chat_id": chat,
        "text": mensaje,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
        "disable_notification": silencioso,
    }
    if responder_a:
        payload["reply_parameters"] = {"message_id": responder_a, "allow_sending_without_reply": True}
    try:
        res = requests.post(url, json=payload, timeout=15)
        if res.status_code == 200:
            stats["ok"] += 1
            print("✅ Mensaje enviado a Telegram.")
            return True
        print(f"❌ Error de Telegram ({res.status_code}): {sin_secretos(res.text)}")
        if res.status_code == 429:  # demasiados mensajes seguidos
            espera = res.json().get("parameters", {}).get("retry_after", 5)
            time.sleep(espera + 1)
            return enviar_telegram(mensaje, silencioso, responder_a, chat)
    except Exception as e:
        print(f"❌ Excepción conectando a Telegram: {sin_secretos(e)}")
    stats["fallos_telegram"] += 1
    return False


def comprobar_telegram():
    """Diagnóstico completo del bot antes de buscar nada."""
    print("\n========== DIAGNÓSTICO TELEGRAM ==========")
    if not TELEGRAM_TOKEN or not cargar_usuarios():
        print("❌ Faltan los secrets TELEGRAM_TOKEN y/o TELEGRAM_CHAT_ID (o TELEGRAM_USUARIOS) en GitHub "
              "(Settings → Secrets and variables → Actions → pestaña 'Secrets', no 'Variables').")
        print(f"   TELEGRAM_TOKEN presente: {bool(TELEGRAM_TOKEN)} | usuarios configurados: {len(cargar_usuarios())}")
        sys.exit(1)
    if ":" not in TELEGRAM_TOKEN:
        print("❌ El token no tiene el formato de BotFather (123456789:AA...). ¿Has pegado otra cosa?")
        sys.exit(1)
    if TELEGRAM_TOKEN.lower().startswith("bot"):
        print("❌ El token empieza por 'bot'. Quita ese prefijo: el script ya lo añade.")
        sys.exit(1)

    api = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
    r = requests.get(f"{api}/getMe", timeout=15)
    if r.status_code != 200:
        print(f"❌ Token NO válido ({r.status_code}): {sin_secretos(r.text)}")
        print("   Pide uno nuevo a @BotFather (/mybots → API Token) y actualiza el secret.")
        sys.exit(1)
    print("✅ Token válido.")   # sin nombre del bot ni chat_id: el log puede ser público

    usuarios = cargar_usuarios()
    for u in usuarios[1:]:   # los demás usuarios: solo se avisa si fallan
        rr = requests.get(f"{api}/getChat", params={"chat_id": u["chat"]}, timeout=15)
        print(f"{'✅' if rr.status_code == 200 else '⚠️ '} Usuario «{u['nombre']}»: "
              + ("el bot puede escribirle." if rr.status_code == 200
                 else "el bot NO puede escribirle (¿le ha enviado /start?)."))
    r = requests.get(f"{api}/getChat", params={"chat_id": usuarios[0]["chat"]}, timeout=15)
    if r.status_code == 200:
        print(f"✅ El bot puede escribir a «{usuarios[0]['nombre']}» (administrador).")
        return

    print(f"❌ El bot NO puede escribir en ese chat_id ({r.status_code}): {sin_secretos(r.text)}")
    print("   Causas típicas: chat_id equivocado, o nunca le has enviado /start al bot,")
    print("   o es un grupo y le falta el '-' (o el '-100') delante del número.")
    print("   👉 Abre Telegram, busca tu bot, pulsa INICIAR / envía /start y vuelve a lanzar el workflow.")

    # Intentamos descubrir el chat_id correcto a partir de los últimos mensajes recibidos
    wh = requests.get(f"{api}/getWebhookInfo", timeout=15).json().get("result", {})
    if wh.get("url"):
        print("   ⚠️ El bot tiene un webhook activo; eso impide leer mensajes con getUpdates.")
    # No se muestran los chat_id ni los nombres de quien escribe al bot (el log puede ser público).
    print("   Para ver tu chat_id: envía /start al bot y abre en el navegador")
    print("   https://api.telegram.org/bot<TU_TOKEN>/getUpdates  →  busca \"chat\":{\"id\": …")
    sys.exit(1)


def limite_de(web, item):
    return item.get("max_precio_discogs", item["max_precio"]) if web == "Discogs" else item["max_precio"]


def es_gran_chollo(web, item, res):
    """Gran chollo = precio (con el envío estimado, en Discogs) muy por debajo
    del límite: por defecto, el 60 % o menos. En discos.json se puede fijar
    un umbral propio en euros con "gran_chollo"."""
    precio = res.get("precio_total", res["precio"])
    umbral = item.get("gran_chollo", UMBRAL_GRAN_CHOLLO * limite_de(web, item))
    return round(precio, 2) <= round(umbral, 2)


def formatear(web, emoji, item, res):
    e = html.escape
    limite = limite_de(web, item)
    precio = res.get("precio_total", res["precio"])
    if es_gran_chollo(web, item, res):
        rebaja = round(100 * (1 - precio / limite)) if limite else 0
        cabecera = (f"🚨🔥 <b>¡GRAN CHOLLO en {web.upper()}!</b> 🔥🚨\n"
                    f"<b>{rebaja} % por debajo de tu límite</b>")
    else:
        cabecera = f"{emoji} <b>¡Chollo en {web}!</b>"
    return (
        f"{cabecera}\n\n"
        f"<b>Buscado:</b> {e(item['artista'])} - {e(item['disco'])}\n"
        f"<b>Anuncio:</b> {e(str(res['titulo']))}\n"
        f"<b>Precio:</b> {res['precio']:.2f} € (Límite: {limite} €)\n\n"
        f"🔗 <a href=\"{e(res['link'], quote=True)}\">Ver en {web}</a>"
    )


_NO_VINILO = re.compile(
    r"\b(cd|cds|cdr|dvd|blu-?ray|cassette|casete|cassete|musicassetta|musicasetta|cinta|"
    r"camiseta|t-?shirt|sudadera|poster|póster|libro|funko|taza|chapa|puzzle)\b", re.I)


# Formatos que NO son un LP: singles y EPs de 7", 10", maxis, 45 rpm…
# Ojo: "singles" en plural (p. ej. "The Singles", un recopilatorio) NO se descarta.
_NO_LP = re.compile(
    r"(?<![\d.,])(7|10)\s?(\"|”|“|″|''|’’|´´|``|pulgadas|pulg\.?|inch(es)?|in)(?![\w])"
    r"|\b45\s?(rpm|r\.p\.m\.?|vueltas|rev|giri|tours?|t|u/?min|upm|toeren)\b"
    r"|(?<![\d.,])45\s?(\"|”|“|″|''|’’|´´|``)"   # "45''" (45 rpm escrito como si fueran pulgadas)
    r"|\b(single|sencillo|singolo|maxi|maxisingle|maxi-single|ep|flexi|flexidisc)\b",
    re.I)


def parece_vinilo(titulo, item=None):
    """Descarta CDs, casetes, camisetas, pósters… y también singles/EPs
    (7", 10", 45 rpm, "single", "maxi"…), salvo que en discos.json el disco
    lleve "formato": "single"."""
    titulo = str(titulo)
    if _NO_VINILO.search(titulo):
        return False
    if item is not None and str(item.get("formato", "LP")).lower() == "single":
        return True
    return not _NO_LP.search(titulo)


_NUMEROS = {"1": "one", "2": "two", "3": "three", "4": "four", "5": "five",
            "6": "six", "7": "seven", "8": "eight", "9": "nine", "10": "ten"}
_RELLENO = {"vinilo", "vinyl", "vinile", "vinyle", "lp", "disco", "album"}


def _titulo_corto_ok(palabras, disco, artista):
    """Para discos de una sola palabra ("1", "Legend", "Casa") no basta con que
    la palabra aparezca en cualquier parte: tiene que ir pegada al artista
    ("Beatles 1", "Bob Marley - Legend", "Casa Iván Ferreiro").
    Si es un número, solo vale justo después del artista, para que no cuelen
    "1 vinilo de los Beatles 1969" y similares."""
    numero = disco.isdigit()
    sin_relleno = [w for w in palabras if w not in _RELLENO]
    pos_artista = [i for i, w in enumerate(sin_relleno) if w in artista]
    if not pos_artista:
        return False
    ini, fin = min(pos_artista), max(pos_artista)
    if disco in sin_relleno[fin + 1:fin + 2]:
        return True
    if not numero and disco in sin_relleno[max(0, ini - 1):ini]:
        return True
    return False


def _menciona_artista(palabras, item):
    """El anuncio tiene que nombrar al artista: basta su palabra más larga
    (normalmente el apellido: "Marley", "Fitzgerald"), el nombre junto
    ("R.E.M." -> "rem") o sus iniciales ("CCR"). En discos.json se pueden
    añadir otros nombres con "alias_artista": ["CCR", "Creedence"]."""
    t = set(palabras)
    juntas = "".join(palabras)
    for nombre in [item["artista"]] + list(item.get("alias_artista", [])):
        a = _normalizar(nombre)
        if not a:
            continue
        if max(a, key=len) in t or "".join(a) in juntas:
            return True
        if len(a) >= 2 and "".join(w[0] for w in a) in t:
            return True
    return False


def es_relevante(item, titulo):
    """Vinted y Wallapop devuelven cualquier cosa que se parezca a la búsqueda.
    Exigimos que el anuncio nombre el disco (todas sus palabras si es corto,
    al menos el 75 % si es largo) y al artista. Los títulos de una sola
    palabra tienen que ir junto al artista. En discos.json se puede afinar cada disco con:
      "alias":   ["One"]                 otros nombres con los que se anuncia
      "excluir": ["1962", "1967", "box"] palabras que descartan el anuncio"""
    palabras = _normalizar(titulo)
    t = set(palabras)
    artista = _normalizar(item["artista"])

    excluir = {w for x in item.get("excluir", []) for w in _normalizar(x)}
    if t & excluir:
        return False
    if not _menciona_artista(palabras, item):
        return False   # p. ej. "Best of UB40 - Greatest Hits" buscando Queen

    # Disco que se llama igual que el grupo y grupo con "The" ("The Band – The Band",
    # "The Doors – The Doors"): sin el "The" queda una palabra corriente ("band") que
    # aparece en mil anuncios (Nina Hagen Band, Band of Gypsys…). Se exige el nombre
    # completo, "the band", y que no sea parte de otro ("the band of…").
    if _normalizar(item["disco"]) == artista and item["artista"].strip().lower().startswith("the "):
        import re, unicodedata
        crudo = unicodedata.normalize("NFKD", str(titulo)).encode("ascii", "ignore").decode().lower()
        crudo = " " + " ".join(re.sub(r"[^a-z0-9]+", " ", crudo).split()) + " "
        nombre = " the " + " ".join(artista) + " "
        pos = crudo.find(nombre)
        while pos != -1:
            if not crudo[pos + len(nombre):].startswith("of "):
                return True
            pos = crudo.find(nombre, pos + 1)
        return False

    variantes = [item["disco"]] + list(item.get("alias", []))
    if item["disco"].strip() in _NUMEROS:
        variantes.append(_NUMEROS[item["disco"].strip()])

    for variante in variantes:
        disco = _normalizar(variante)
        if not disco:
            continue
        if len(disco) == 1 and disco != artista:
            nombres = set(artista)
            for n in [item["artista"]] + list(item.get("alias_artista", [])):
                a = _normalizar(n)
                nombres |= set(a)
                if len(a) >= 2:
                    nombres.add("".join(w[0] for w in a))  # iniciales: CCR, RHCP…
            if _titulo_corto_ok(palabras, disco[0], nombres):
                return True
            continue
        aciertos = sum(1 for w in disco if w in t)
        necesarios = len(disco) if len(disco) <= 3 else 0.75 * len(disco)
        if aciertos >= necesarios:
            return True
    return False


def a_precio(valor):
    """Wallapop y Vinted devuelven el precio como número o como
    {'amount': ..., 'currency': ...}. Esto acepta ambos formatos."""
    if isinstance(valor, dict):
        valor = valor.get("amount")
    try:
        return float(valor)
    except (TypeError, ValueError):
        return 0.0


# ---------------------------------------------------------------- Wallapop

_wallapop = {"bloqueado": False, "fallos_403": 0, "aciertos": 0, "por_cloudflare": False}


def _wallapop_por_cloudflare(params):
    """Misma búsqueda, pero hecha desde Cloudflare (otras IP que las de GitHub)."""
    if not (WORKER_URL and CLAVE_WEBHOOK):
        return None
    try:
        return requests.get(f"{WORKER_URL}/wallapop", params=params,
                            headers={"X-Clave": CLAVE_WEBHOOK}, timeout=30)
    except Exception as e:
        print(f"   Wallapop por Cloudflare: {sin_secretos(repr(e))}")
        return None


def buscar_wallapop(item):
    busqueda = f"vinilo {item['artista']} {item['disco']}"
    url = "https://api.wallapop.com/api/v3/search"
    params = {
        "keywords": busqueda,
        "source": "search_box",
        "order_by": "newest",
        # Centro de España; sin coordenadas la API a veces no devuelve nada
        "latitude": 40.4168,
        "longitude": -3.7038,
    }
    headers = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "es-ES,es;q=0.9",
        "Origin": "https://es.wallapop.com",
        "Referer": "https://es.wallapop.com/",
        "X-DeviceOS": "0",
        # Desde diciembre de 2026 la API responde 403 a todo lo que no lleve esta cabecera
        "X-Platform": "web",
    }
    if _wallapop["bloqueado"]:
        return []
    try:
        r = None
        if _wallapop["por_cloudflare"]:
            r = _wallapop_por_cloudflare(params)
        if r is None:
            r = requests.get(url, params=params, headers=headers, timeout=15)
            if r.status_code == 403 and cffi_requests:
                # Segundo intento imitando la huella de un Chrome de verdad
                r = cffi_requests.get(url, params=params, headers=headers, impersonate="chrome", timeout=20)
            if r.status_code == 403:
                # Tercer intento: desde Cloudflare. Si funciona, se sigue así toda la pasada.
                r2 = _wallapop_por_cloudflare(params)
                if r2 is not None and r2.status_code != 200 and not _wallapop.get("aviso_cf"):
                    _wallapop["aviso_cf"] = True
                    print(f"   Wallapop por Cloudflare: HTTP {r2.status_code} {sin_secretos(r2.text[:120])!r}")
                if r2 is None and not _wallapop.get("aviso_cf"):
                    _wallapop["aviso_cf"] = True
                    print("   Wallapop por Cloudflare: no configurado (faltan WORKER_URL o CLAVE_WEBHOOK).")
                if r2 is not None and r2.status_code == 200:
                    if not _wallapop["por_cloudflare"]:
                        print("   Wallapop rechaza a GitHub (403): se busca a través de Cloudflare.")
                    _wallapop["por_cloudflare"] = True
                    r = r2
        if r.status_code != 200:
            registrar_error("Wallapop", sin_secretos(f"HTTP {r.status_code} buscando '{busqueda}': {r.text[:150]}"))
            if r.status_code == 403:
                _wallapop["fallos_403"] += 1
                if _wallapop["fallos_403"] >= 3 and not _wallapop["aciertos"]:
                    _wallapop["bloqueado"] = True
                    print("   Wallapop rechaza todas las peticiones (403). Se omite en el resto de la pasada.")
            return []
        _wallapop["aciertos"] += 1
        data = r.json()
        # Formato actual: data.section.payload.items  /  formato antiguo: search_objects
        objetos = (data.get("data", {}).get("section", {}).get("payload", {}).get("items")
                   or data.get("search_objects")
                   or [])
        encontrados = []
        for obj in objetos:
            it = obj.get("item", obj)  # en el formato antiguo venía envuelto en "item"
            precio = a_precio(it.get("price"))
            slug = it.get("web_slug")
            if slug and 0 < precio <= item["max_precio"] and parece_vinilo(it.get("title", ""), item) \
                    and es_relevante(item, it.get("title", "")):
                encontrados.append({
                    "titulo": it.get("title", ""),
                    "precio": precio,
                    "link": f"https://es.wallapop.com/item/{slug}",
                })
        print(f"   Wallapop: {len(objetos)} anuncios, {len(encontrados)} por debajo del límite")
        return encontrados
    except Exception as e:
        registrar_error("Wallapop", f"Excepción buscando '{busqueda}': {e!r}")
    return []


# ---------------------------------------------------------------- Vinted
#
# Vinted bloquea las peticiones que "no parecen" un navegador. La librería
# requests se delata por su huella TLS, así que aquí usamos curl_cffi, que
# imita a Chrome. Si no está instalada, se intenta igualmente con requests.

_vinted = {"session": None, "bloqueado": False, "vacias": 0}


def _nueva_sesion_vinted():
    if cffi_requests:
        s = cffi_requests.Session(impersonate="chrome")
    else:
        print("   (curl_cffi no instalado: Vinted probablemente bloqueará la petición)")
        s = requests.Session()
        s.headers.update({"User-Agent": UA})
    s.headers.update({"Accept-Language": "es-ES,es;q=0.9"})
    r = s.get("https://www.vinted.es/", timeout=20)
    cookies = s.cookies.get_dict() if hasattr(s.cookies, "get_dict") else dict(s.cookies)
    if "access_token_web" in cookies:
        print(f"   Vinted: sesión obtenida (HTTP {r.status_code}).")
    else:
        registrar_error("Vinted", f"Sin cookie de sesión al abrir la portada (HTTP {r.status_code}). "
                                  f"Cookies recibidas: {sorted(cookies)}. Inicio de la respuesta: "
                                  f"{r.text[:120]!r}")
    return s


_RE_VINTED = re.compile(
    r'href="(?:https://www\.vinted\.es)?/items/(\d+-[^"?]*)[^"]*"[^>]*?title="([^"]*)"')
_RE_EUROS = re.compile(r"(\d+(?:[.,]\d{1,2})?)\s?€")
# Formato de diciembre de 2026: el texto del anuncio va en la imagen
#   <img alt="Artista - Disco - Vinilo, estado: Muy bueno, 20.00 €, 21.70 €" ...
#        data-testid="product-item-id-11037391988--image--img"/>
# y el enlace /items/11037391988-slug?referrer=catalog va después, sin title.
_RE_VINTED_IMG = re.compile(r"<img\b[^>]*>", re.S)
_RE_VINTED_ID_IMG = re.compile(r'product-item-id-(\d+)--image--img')
_RE_VINTED_TXT = re.compile(r'\b(?:alt|title)="([^"]*€[^"]*)"')
_RE_VINTED_HREF = re.compile(r'href="(?:https://www\.vinted\.es)?/items/((\d+)-[^"?]*)')


def _anuncios_vinted(pagina):
    """[(ruta, texto)] de la página del catálogo, en el formato que tenga ahora."""
    rutas = {}
    for ruta, ident in _RE_VINTED_HREF.findall(pagina):
        rutas.setdefault(ident, ruta)
    anuncios, vistos = [], set()
    for etiqueta in _RE_VINTED_IMG.findall(pagina):
        m_id, m_txt = _RE_VINTED_ID_IMG.search(etiqueta), _RE_VINTED_TXT.search(etiqueta)
        if m_id and m_txt and m_id.group(1) not in vistos:
            vistos.add(m_id.group(1))
            anuncios.append((rutas.get(m_id.group(1), m_id.group(1)), m_txt.group(1)))
    for ruta, texto in _RE_VINTED.findall(pagina):          # formato anterior
        ident = ruta.split("-")[0]
        if ident not in vistos:
            vistos.add(ident)
            anuncios.append((ruta, texto))
    return anuncios


def _vinted_api(item, busqueda):
    """La misma búsqueda que hace la web por dentro (JSON). Devuelve la lista de
    anuncios, o None si la API no responde bien (entonces se lee la página)."""
    r = _vinted["session"].get(
        "https://www.vinted.es/api/v2/catalog/items",
        params={"search_text": busqueda, "order": "newest_first", "per_page": 96, "page": 1},
        headers={"Accept": "application/json, text/plain, */*",
                 "Referer": "https://www.vinted.es/catalog?search_text=" + requests.utils.quote(busqueda)},
        timeout=30)
    try:
        datos = r.json() if r.status_code == 200 else None
    except ValueError:
        datos = None
    if not isinstance(datos, dict) or not isinstance(datos.get("items"), list):
        if not _vinted.get("aviso_api"):
            _vinted["aviso_api"] = True
            print(f"   Vinted: la API responde HTTP {r.status_code}; se lee la página del catálogo.")
        _vinted["api"] = False       # no se vuelve a intentar en esta pasada
        return None
    anuncios = datos["items"]
    encontrados = []
    for a in anuncios:
        titulo = str(a.get("title") or "")
        precio = a_precio(a.get("price") or a.get("price_numeric") or 0)
        enlace = a.get("url") or (f"https://www.vinted.es/items/{a['id']}" if a.get("id") else "")
        if enlace.startswith("/"):
            enlace = "https://www.vinted.es" + enlace
        if enlace and 0 < precio <= item["max_precio"] and parece_vinilo(titulo, item) \
                and es_relevante(item, titulo):
            encontrados.append({"titulo": titulo, "precio": precio, "link": enlace})
    if not anuncios:
        _vinted["vacias"] += 1
    print(f"   Vinted: {len(anuncios)} anuncios, {len(encontrados)} por debajo del límite")
    return encontrados


def _diagnostico_vinted(pagina):
    """Pistas en el log (sin datos personales) para ver qué devuelve ahora Vinted."""
    t = re.search(r"<title>(.*?)</title>", pagina, re.S)
    print(f"   [diagnóstico Vinted] {len(pagina)} bytes; título: {t.group(1).strip()[:80] if t else '¿?'}; "
          f"enlaces /items/: {pagina.count('/items/')}; "
          f"datadome: {'datadome' in pagina.lower()}; challenge: {'challenge' in pagina.lower()}")
    i = pagina.find("/items/")
    if i != -1:
        print("   [diagnóstico Vinted] " + re.sub(r"\s+", " ", pagina[max(0, i - 200):i + 300]))


def buscar_vinted(item):
    """Vinted retiró /api/v2/catalog/items (da 404). Ahora los resultados
    vienen dentro de la página del catálogo: cada anuncio es un enlace
    /items/... con un title del tipo
    'Nirvana Nevermind, Estado: Muy bueno, 15.00 €, 16.45 €'
    (precio del vendedor y precio con la protección al comprador)."""
    if _vinted["bloqueado"]:
        return []
    busqueda = f"vinilo {item['artista']} {item['disco']}"
    try:
        if _vinted["session"] is None:
            _vinted["session"] = _nueva_sesion_vinted()
        if _vinted.get("api", True):
            desde_api = _vinted_api(item, busqueda)
            if desde_api is not None:
                return desde_api
        r = _vinted["session"].get(
            "https://www.vinted.es/catalog",
            params={"search_text": busqueda, "order": "newest_first"},
            headers={"Referer": "https://www.vinted.es/"},
            timeout=30)
        if r.status_code != 200:
            registrar_error("Vinted", f"HTTP {r.status_code} buscando '{busqueda}': {r.text[:150]!r}")
            if r.status_code == 403:
                _vinted["bloqueado"] = True
                print("   Vinted bloquea esta IP (403). Se omite Vinted en el resto de la pasada.")
            return []

        vistos_aqui, encontrados, total = set(), [], 0
        for ruta, titulo_attr in _anuncios_vinted(r.text):
            if ruta in vistos_aqui:
                continue
            vistos_aqui.add(ruta)
            total += 1
            texto = html.unescape(titulo_attr)
            precios = _RE_EUROS.findall(texto)
            if not precios:
                continue
            precio = a_precio(precios[0].replace(",", "."))
            titulo = re.split(r",\s*(?:estado|marca|talla):", texto, flags=re.I)[0]
            if 0 < precio <= item["max_precio"] and parece_vinilo(titulo, item) and es_relevante(item, titulo):
                encontrados.append({"titulo": titulo, "precio": precio,
                                    "link": f"https://www.vinted.es/items/{ruta}"})
        if total == 0:
            # Puede ser simplemente que no haya anuncios. Solo es un problema si pasa
            # en TODAS las búsquedas (se comprueba en el resumen final).
            _vinted["vacias"] += 1
            if _vinted["vacias"] == 1:
                _diagnostico_vinted(r.text)
        print(f"   Vinted: {total} anuncios, {len(encontrados)} por debajo del límite")
        return encontrados
    except Exception as e:
        registrar_error("Vinted", f"Excepción buscando '{busqueda}': {e!r}")
    return []


# ---------------------------------------------------------------- Discogs (opcional)

# Discogs no deja saber desde qué país vende cada vendedor (ni por la API ni,
# de forma fiable, desde la web), así que filtramos de otra manera:
#  1. Se suma un margen de envío estimado al precio más bajo antes de compararlo.
#  2. Solo cuentan las ediciones cuyo título coincide de verdad con el disco
#     (evita recopilatorios, singles y ediciones de otros discos).
#  3. Se ignoran ediciones con muy pocas copias a la venta (suelen ser caras o raras).
#  4. Solo se avisa de la edición más barata de cada disco.
# En discos.json puedes poner "max_precio_discogs" a un disco concreto
# para usar un límite distinto solo en Discogs (o 0 para no buscarlo allí).
DISCOGS_MARGEN_ENVIO = float(os.environ.get("DISCOGS_MARGEN_ENVIO") or 12)
DISCOGS_MIN_COPIAS = 2


def _normalizar(texto):
    import unicodedata, re
    t = unicodedata.normalize("NFKD", str(texto)).encode("ascii", "ignore").decode().lower()
    t = re.sub(r"\(\d+\)", " ", t)          # "Nirvana (2)" -> "Nirvana"
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return re.sub(r"\bthe\b", " ", t).split()


def _coincide(item, titulo_discogs):
    """Discogs devuelve 'Artista - Título'. Exige que el artista y el título
    buscados estén en el sitio que les corresponde."""
    if " - " not in titulo_discogs:
        return False
    artista_d, disco_d = titulo_discogs.split(" - ", 1)
    a_buscado, d_buscado = _normalizar(item["artista"]), _normalizar(item["disco"])
    a_d, d_d = _normalizar(artista_d), _normalizar(disco_d)
    if not set(a_buscado) <= set(a_d):
        return False
    # El título buscado debe aparecer seguido dentro del de la edición, sin que
    # sea un lote de varios discos ("Nevermind / In Utero") ni añada demasiado.
    if " / " in disco_d or len(d_d) > len(d_buscado) + 3:
        return False
    n = len(d_buscado)
    return any(d_d[i:i + n] == d_buscado for i in range(len(d_d) - n + 1))


def buscar_discogs(item):
    """La API de Discogs no permite listar anuncios, pero sí da el precio
    más bajo en venta de cada edición. Necesita el secret DISCOGS_TOKEN
    (discogs.com/settings/developers → Generate new token)."""
    if not DISCOGS_TOKEN:
        return []
    limite = item.get("max_precio_discogs", item["max_precio"])
    if not limite:
        return []
    headers = {"User-Agent": "CazadorVinilos/1.0",
               "Authorization": f"Discogs token={DISCOGS_TOKEN}"}
    try:
        r = requests.get("https://api.discogs.com/database/search", headers=headers, timeout=15,
                         params={"artist": item["artista"], "release_title": item["disco"],
                                 "format": "Vinyl", "type": "release", "per_page": 15})
        if r.status_code != 200:
            registrar_error("Discogs", f"HTTP {r.status_code}: {r.text[:150]}")
            return []
        resultados = r.json().get("results", [])
        quiere_single = str(item.get("formato", "LP")).lower() == "single"

        def formato_ok(rel):
            fmts = {str(f).lower() for f in rel.get("format", [])}
            es_single = bool(fmts & {'7"', '10"', "single", "ep", "maxi-single", "45 rpm"})
            if quiere_single:
                return es_single
            return "lp" in fmts and not es_single

        validos = [rel for rel in resultados
                   if _coincide(item, rel.get("title", "")) and formato_ok(rel)]
        encontrados = []
        for rel in validos:
            time.sleep(1.1)  # límite: 60 peticiones/minuto
            st = requests.get(f"https://api.discogs.com/marketplace/stats/{rel['id']}",
                              headers=headers, params={"curr_abbr": "EUR"}, timeout=15)
            if st.status_code != 200:
                continue
            datos = st.json()
            if (datos.get("num_for_sale") or 0) < DISCOGS_MIN_COPIAS:
                continue
            lp = datos.get("lowest_price") or {}
            precio = a_precio(lp.get("value"))
            if lp.get("currency") == "EUR" and 0 < precio and precio + DISCOGS_MARGEN_ENVIO <= limite:
                extra = " · ".join(x for x in [rel.get("country"), str(rel.get("year") or "")] if x)
                encontrados.append({
                    "titulo": f"{rel.get('title', '')} ({extra}) · {datos.get('num_for_sale')} en venta "
                              f"· con envío estimado ≈ {precio + DISCOGS_MARGEN_ENVIO:.0f} €",
                    "precio": precio,
                    "precio_total": precio + DISCOGS_MARGEN_ENVIO,
                    "link": f"https://www.discogs.com/sell/release/{rel['id']}?sort=price%2Casc",
                })
        encontrados.sort(key=lambda x: x["precio"])
        print(f"   Discogs: {len(resultados)} ediciones encontradas, {len(validos)} del disco correcto, "
              f"{len(encontrados)} bajo el límite con envío")
        return encontrados[:1]  # solo la más barata
    except Exception as e:
        registrar_error("Discogs", f"Excepción: {e!r}")
    return []


# ---------------------------------------------------------------- Comprados
#
# Para quitar un disco de la búsqueda cuando lo compras:
#   · en Telegram, RESPONDE a cualquier aviso de ese disco con la palabra "comprado"
#     (o escribe "/comprado Artista Disco", vale aproximado: "nirvana nevermin"),
#     y en la siguiente pasada se marca solo;
#   · o en discos.json añade a mano "comprado": "2026-10-22" a ese disco.
# Los discos comprados se quedan en la lista (como registro) pero ya no se buscan.
# Para volver a buscarlo, borra la línea "comprado" o responde "descomprado".
# Puedes añadir lo que pagaste: "comprado 15€".
# Otras órdenes para el bot:
#   /registrar Artista - Disco 12€   apunta como comprado un disco que no estaba
#                                    en la lista (p. ej. uno que cayó en un pack)
#   /amestar Artista - Disco - 15    añade un disco a la búsqueda (también /buscar)
#   /llista                          lista los discos que se buscan (/llista compraos: los comprados)
#   /axuda                           recuerda todas las órdenes

def guardar_discos(discos, filename):
    def fmt(o):
        lineas = [f"    {json.dumps(k, ensure_ascii=False)}: "
                  f"{json.dumps(v, ensure_ascii=False).replace(chr(34) + ',' + chr(34), chr(34) + ', ' + chr(34))}"
                  for k, v in o.items()]
        return "  {\n" + ",\n".join(lineas) + "\n  }"
    import unicodedata

    def clave(texto):
        return unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode().lower()
    discos.sort(key=lambda d: (clave(d["artista"]), clave(d["disco"])))  # orden alfabético
    os.makedirs(os.path.dirname(filename) or ".", exist_ok=True)
    with open(filename, "w", encoding="utf-8") as f:
        f.write("[\n" + ",\n".join(fmt(d) for d in discos) + "\n]\n")


def _separar_precio(texto, exigir_euro=False):
    """Separa un precio escrito al final: 'Nirvana - Nevermind 15€' -> ('Nirvana - Nevermind', 15.0).
    Un número sin € solo cuenta como precio si no es el propio título ("Beatles - 1")
    y, con exigir_euro=True, solo si lleva € o "eur"."""
    m = re.search(r"\s+(\d+(?:[.,]\d{1,2})?)\s*(€|eur|euros?)?\s*$", texto, re.I)
    if not m:
        return texto, None
    resto = texto[:m.start()].strip()
    # "Los Piratas - Ultrasónica - 15": el último guion separa el precio,
    # siempre que quede "Artista - Disco" delante (si no, "Beatles - 1" es el título)
    if resto.endswith("-"):
        sin_guion = resto[:-1].strip()
        if " - " in sin_guion:
            valor = float(m.group(1).replace(",", "."))
            return sin_guion, int(valor) if valor.is_integer() else valor
    valor = float(m.group(1).replace(",", "."))
    valor = int(valor) if valor.is_integer() else valor   # 25 en vez de 25.0 en discos.json
    if m.group(2):
        return resto, valor
    if exigir_euro or resto.endswith("-"):
        return texto, None
    return resto, valor


def alta_desde_telegram(orden, texto, discos, por_nombre, message_id):
    """/registrar Artista - Disco [precio]  -> lo apunta como comprado (fuera de lista)
       /buscar    Artista - Disco precio    -> lo añade a la búsqueda con ese límite"""
    cuerpo = texto.split(" ", 1)[1].strip() if " " in texto else ""
    cuerpo, precio = _separar_precio(cuerpo)
    if " - " not in cuerpo:
        ejemplo = "/registrar Bob Dylan - Blonde on Blonde 12€" if orden == "registrar" \
            else f"/{orden} Los Piratas - Ultrasónica - 15"
        enviar_telegram(f"✍️ Escríbelo así, con un guion entre artista y disco:\n{ejemplo}",
                        responder_a=message_id)
        return False
    artista, titulo = (x.strip() for x in cuerpo.split(" - ", 1))
    existente = por_nombre.get(f"{artista} - {titulo}".lower())
    if orden in ("buscar", "amestar"):
        if not precio:
            enviar_telegram("💶 Dime también el precio máximo, p. ej.:\n"
                            f"/{orden} {html.escape(artista)} - {html.escape(titulo)} - 20",
                            responder_a=message_id)
            return False
        if existente:
            existente["max_precio"] = precio
            existente.pop("comprado", None)
            aviso = f"🔁 Ya estaba en la lista: ahora lo busco con límite de {precio:g} €."
        else:
            nuevo = {"artista": artista, "disco": titulo, "max_precio": precio}
            discos.append(nuevo)
            por_nombre[f"{artista} - {titulo}".lower()] = nuevo
            aviso = f"🔎 Añadido a la búsqueda con límite de {precio:g} €."
    else:  # registrar
        d = existente or {"artista": artista, "disco": titulo, "max_precio": 0, "fuera_de_lista": True}
        d["comprado"] = hoy().isoformat()
        if precio is not None:
            d["precio_pagado"] = precio
        if not existente:
            discos.append(d)
            por_nombre[f"{artista} - {titulo}".lower()] = d
        aviso = ("📀 Apuntado en tu registro de comprados." + (f" Pagado: {precio:g} €." if precio else "")
                 + (aviso_modo_ahorro() if MODO_AHORRO else ""))
    enviar_telegram(f"<b>{html.escape(artista)} - {html.escape(titulo)}</b>\n{aviso}",
                    responder_a=message_id)
    return True


AYUDA_BOT = (
    "🎵 <b>Órdenes del Cazador de Vinilos</b>\n\n"
    "/llista — discos que estoy buscando\n"
    "/llista compraos — discos que ya compraste\n"
    "/resultados — lo que hay a la venta ahora dentro de tus límites (/resultados police: solo ese)\n"
    "/amestar Artista - Disco - 15 — añadir un disco a la búsqueda (o cambiar su límite).\n"
    "   Puedes mandar varios en un mensaje, uno por línea\n"
    "comprado — respondiendo a un aviso; también «comprado 15» con lo que pagaste\n"
    "/comprado Artista Disco — marcar como comprado (vale aproximado)\n"
    "/registrar Artista - Disco 12€ — apuntar una compra que no estaba en la lista\n"
    "descomprado — respondiendo a la confirmación, para volver a buscarlo\n\n"
    "⏱️ /llista y /resultados contesto al momento; los cambios en la lista tardan un minuto o dos."
)


def enviar_lista(discos, texto, message_id):
    """/llista -> discos que se buscan; /llista compraos -> los comprados."""
    e = html.escape
    comprados = any(w in texto.lower() for w in ("comprad", "comprao", "mercad", "mercao"))
    if comprados:
        sel = [d for d in discos if d.get("comprado")]
        titulo = f"📀 <b>Comprados ({len(sel)})</b>"
        linea = lambda d: (f"• {e(d['artista'])} – <i>{e(d['disco'])}</i> · {e(str(d['comprado']))}"
                           + (f" · {d['precio_pagado']:g} €" if d.get("precio_pagado") is not None else ""))
    else:
        sel = [d for d in discos if not d.get("comprado")]
        titulo = f"🔎 <b>Estoy buscando {len(sel)} discos</b>"
        linea = lambda d: f"• {e(d['artista'])} – <i>{e(d['disco'])}</i> · ≤ {d['max_precio']:g} €"
    if not sel:
        enviar_telegram(titulo + "\n\n(ninguno)", responder_a=message_id)
        return
    import unicodedata
    clave = lambda t: unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode().lower()
    sel = sorted(sel, key=lambda d: (clave(d["artista"]), clave(d["disco"])))
    # Telegram admite 4096 caracteres por mensaje: se trocea si hace falta
    trozos, actual = [], titulo + "\n"
    for d in sel:
        l = "\n" + linea(d)
        if len(actual) + len(l) > 3800:
            trozos.append(actual)
            actual = ""
        actual += l
    trozos.append(actual)
    for i, t in enumerate(trozos):
        enviar_telegram(t, responder_a=message_id if i == 0 else None)


def cargar_resultados(archivo):
    try:
        with open(archivo, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"actualizado": None, "discos": []}


def guardar_resultados(datos, archivo):
    os.makedirs(os.path.dirname(archivo) or ".", exist_ok=True)
    with open(archivo, "w", encoding="utf-8") as f:
        json.dump(datos, f, ensure_ascii=False, indent=1)


def enviar_resultados(archivo, texto, message_id):
    """/resultados [filtro] -> lo que hay a la venta ahora mismo dentro de tu límite,
    según la última pasada completa. Con filtro: solo los discos que lo contengan
    (/resultados police)."""
    e = html.escape
    datos = cargar_resultados(archivo)
    filtro = " ".join(_normalizar(texto.split(" ", 1)[1])) if " " in texto.strip() else ""
    discos = [d for d in datos.get("discos", [])
              if not filtro or filtro in " ".join(_normalizar(f"{d['artista']} {d['disco']}"))]
    cuando = datos.get("actualizado") or "todavía no hay ninguna pasada guardada"
    if not discos:
        enviar_telegram(f"🔍 Ahora mismo no hay nada dentro de tus límites"
                        + (f" para «{e(filtro)}»" if filtro else "") + f".\n<i>Última pasada: {e(cuando)}</i>",
                        responder_a=message_id)
        return
    lineas = [f"🔍 <b>A la venta dentro de tu límite</b> ({len(discos)} discos)\n<i>Última pasada: {e(cuando)}</i>"]
    for d in discos:
        bloque = [f"\n<b>{e(d['artista'])} – {e(d['disco'])}</b> (≤ {d['max_precio']:g} €)"]
        for o in d["ofertas"][:3]:
            bloque.append(f"  • <a href=\"{e(o['link'], quote=True)}\">{o['precio']:.2f} € en {e(o['web'])}</a>"
                          f" — {e(str(o['titulo'])[:60])}")
        lineas.append("\n".join(bloque))
    trozos, actual = [], ""
    for l in lineas:
        if len(actual) + len(l) > 3800:
            trozos.append(actual)
            actual = ""
        actual += l + "\n"
    trozos.append(actual)
    for i, t in enumerate(trozos):
        enviar_telegram(t, responder_a=message_id if i == 0 else None)


def buscar_aproximado(texto, discos):
    """Encuentra el disco aunque lo escribas a medias o con erratas:
    "nirvana nevermin", "Nevermind", "police synchronicity"…
    Devuelve (disco, None) si está claro, (None, [candidatos]) si duda
    y (None, None) si no se parece a ninguno."""
    from difflib import SequenceMatcher
    q = " ".join(_normalizar(texto))
    if not q:
        return None, None
    # Solo el artista ("nirvana", "the police"): preguntamos cuál de sus discos
    del_artista = [d for d in discos if " ".join(_normalizar(d["artista"])) == q]
    if del_artista:
        return (del_artista[0], None) if len(del_artista) == 1 else (None, del_artista)
    puntuados = []
    for d in discos:
        completo = " ".join(_normalizar(f"{d['artista']} {d['disco']}"))
        solo_disco = " ".join(_normalizar(d["disco"]))
        p = max(SequenceMatcher(None, q, completo).ratio(),
                SequenceMatcher(None, q, solo_disco).ratio())
        puntuados.append((p, d))
    puntuados.sort(key=lambda x: -x[0])
    mejor, d1 = puntuados[0]
    segundo = puntuados[1][0] if len(puntuados) > 1 else 0
    if mejor < 0.7:
        return None, None
    if mejor - segundo < 0.08:
        return None, [d for p, d in puntuados[:4] if p >= mejor - 0.08]
    return d1, None


def _partir_ordenes(texto):
    """Separa un mensaje en órdenes, una por línea. Las líneas sin "/" detrás de
    un /amestar, /buscar o /registrar se toman como más discos de esa misma orden:
        /amestar
        Blur - The Best - 20
        Duke Ellington - Best - 18"""
    ordenes, anterior = [], None
    for linea in str(texto).splitlines():
        linea = linea.strip()
        if not linea:
            continue
        palabra = linea.split()[0].lower().lstrip("/").split("@")[0]
        if linea.startswith("/") or palabra in ("comprado", "descomprado"):
            anterior = palabra if palabra in ("amestar", "buscar", "registrar") else None
            if anterior and len(linea.split()) == 1:
                continue          # "/amestar" solo, con los discos en las líneas siguientes
            ordenes.append(linea)
        elif anterior:
            ordenes.append(f"/{anterior} {linea}")
        else:
            ordenes.append(linea)
    return ordenes


def leer_updates(api):
    """De dónde salen los mensajes:
    - Con el servicio de Cloudflare activo, Telegram se los entrega al instante y
      el servicio lanza el workflow «Órdenes de Telegram» con el mensaje dentro
      (evento repository_dispatch). Se lee del archivo del evento, que no aparece
      en el log público.
    - Sin él, se piden a Telegram con getUpdates en cada pasada, como siempre.
      Si el servicio está activo, getUpdates responde 409 y no devuelve nada."""
    if os.environ.get("GITHUB_EVENT_NAME") == "repository_dispatch":
        try:
            with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as f:
                evento = json.load(f)
            update = (evento.get("client_payload") or {}).get("update")
            return ([update] if update else []), False
        except Exception as e:
            print(f"⚠️  No se pudo leer la orden recibida: {sin_secretos(repr(e))}")
            return [], False
    try:
        r = requests.get(f"{api}/getUpdates", params={"timeout": 0}, timeout=20)
        return r.json().get("result", []), True
    except Exception as e:
        print(f"⚠️  No se pudieron leer los mensajes de Telegram: {sin_secretos(repr(e))}")
        return [], True


def procesar_comandos(usuarios, listas):
    """Lee los mensajes escritos al bot desde la última pasada. Cada usuario
    trabaja sobre su propia lista (listas[nombre]). Devuelve los nombres de
    los usuarios cuya lista ha cambiado."""
    por_chat = {str(u["chat"]): u for u in usuarios}
    api = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
    updates, de_getupdates = leer_updates(api)
    if not updates:
        return set()

    cambiados, desconocidos = set(), set()
    for u in updates:
        m = u.get("message") or {}
        chat = str(m.get("chat", {}).get("id"))
        usuario = por_chat.get(chat)
        if not usuario:
            # Alguien que no está dado de alta: no obedece, pero le dice su número
            # para que se lo pase al administrador (una vez por pasada).
            if chat not in desconocidos and m.get("chat", {}).get("type") == "private":
                desconocidos.add(chat)
                enviar_telegram("👋 Este bot es privado.\nSi te han invitado, pásale este número a "
                                f"quien lo administra: <code>{html.escape(chat)}</code>", chat=chat)
            continue
        _chat_actual["id"] = usuario["chat"]
        discos = listas[usuario["nombre"]]
        por_nombre = {f"{d['artista']} - {d['disco']}".lower(): d for d in discos}
        cambiado = False
        # Un mensaje puede traer varias órdenes, una por línea:
        #   /amestar Blur - The Best - 20
        #   /amestar Duke Ellington - Best - 18
        for texto in _partir_ordenes(m.get("text") or ""):
            orden = texto.split()[0].lower().lstrip("/").split("@")[0] if texto else ""
            if orden in ("llista", "lista", "listado"):
                enviar_lista(discos, texto, m.get("message_id"))
                continue
            if orden in ("resultados", "atopaos", "encontrados", "ofertas"):
                enviar_resultados(usuario["resultados"], texto, m.get("message_id"))
                continue
            if orden in ("axuda", "ayuda", "help", "start"):
                enviar_telegram(AYUDA_BOT, responder_a=m.get("message_id"))
                continue
            if orden in ("registrar", "buscar", "amestar"):
                cambiado |= alta_desde_telegram(orden, texto, discos, por_nombre, m.get("message_id"))
                continue
            if orden not in ("comprado", "descomprado"):
                continue
            # "comprado 15" (respondiendo a un aviso) o "/comprado Nirvana Nevermind 15€"
            texto, pagado = _separar_precio(texto, exigir_euro=len(texto.split()) > 2)
            # ¿A qué disco se refiere? Primero, al aviso al que responde…
            nombre = None
            citado = (m.get("reply_to_message") or {}).get("text") or ""
            mt = re.search(r"Buscado:\s*(.+)", citado)
            if mt:
                nombre = mt.group(1).strip()
            # …y si no, a lo escrito detrás de la orden: "/comprado Nirvana - Nevermind"
            if not nombre and " " in texto:
                nombre = texto.split(" ", 1)[1].strip()
            disco = por_nombre.get((nombre or "").lower())
            if not disco and nombre:
                disco, dudas = buscar_aproximado(nombre, discos)
                if dudas:
                    opciones = "\n".join(f"• /{orden} {html.escape(d['artista'])} - {html.escape(d['disco'])}"
                                          for d in dudas)
                    enviar_telegram(f"🤔 «{html.escape(nombre)}» podría ser varios discos. "
                                    f"¿Cuál de estos?\n{opciones}", responder_a=m.get("message_id"))
                    continue
            if not disco:
                enviar_telegram(f"❓ No encuentro «{html.escape(nombre or texto)}» en la lista. "
                                "Responde «comprado» a un aviso o escribe /comprado Artista Disco.\n"
                                "Si es un disco que no estaba en la lista (p. ej. de un pack), usa:\n"
                                "/registrar Artista - Disco 12€",
                                responder_a=m.get("message_id"))
                continue
            nombre = f"{disco['artista']} - {disco['disco']}"
            if orden == "comprado":
                disco["comprado"] = hoy().isoformat()
                if pagado is not None:
                    disco["precio_pagado"] = pagado
                enviar_telegram(f"✅ <b>{html.escape(nombre)}</b> marcado como comprado. "
                                "Ya no lo buscaré. ¡Que lo disfrutes!"
                                + (aviso_modo_ahorro() if MODO_AHORRO else ""),
                                responder_a=m.get("message_id"))
            else:
                disco.pop("comprado", None)
                disco.pop("precio_pagado", None)
                enviar_telegram(f"🔁 Vuelvo a buscar <b>{html.escape(nombre)}</b>.",
                                responder_a=m.get("message_id"))
            cambiado = True
        if cambiado:
            cambiados.add(usuario["nombre"])
    _chat_actual["id"] = None

    # Confirmar a Telegram que ya hemos leído estos mensajes
    if de_getupdates:
        try:
            requests.get(f"{api}/getUpdates", params={"offset": updates[-1]["update_id"] + 1, "timeout": 0},
                         timeout=20)
        except Exception:
            pass
    return cambiados


# ---------------------------------------------------------------- main

_CAMPOS_PERSONALES = {"max_precio", "max_precio_discogs", "gran_chollo", "comprado",
                      "precio_pagado", "fuera_de_lista"}


def plan_de_busqueda(usuarios, listas):
    """Agrupa los discos de todos los usuarios para buscar cada uno UNA vez.
    Dos usuarios comparten búsqueda si piden el mismo disco con los mismos ajustes
    (alias, excluir, formato…); el límite de la búsqueda es el más alto de ellos
    y luego cada uno recibe solo lo que entra en su propio límite."""
    plan = {}
    for u in usuarios:
        for it in listas[u["nombre"]]:
            if it.get("comprado"):
                continue
            base = {k: v for k, v in it.items() if k not in _CAMPOS_PERSONALES}
            clave = json.dumps(base, sort_keys=True, ensure_ascii=False).lower()
            p = plan.setdefault(clave, {"base": base, "quien": []})
            p["quien"].append((u, it))
    for p in plan.values():
        busq = dict(p["base"])
        busq["max_precio"] = max(it["max_precio"] for _, it in p["quien"])
        busq["max_precio_discogs"] = max(limite_de("Discogs", it) for _, it in p["quien"])
        p["item"] = busq
    return list(plan.values())


def preparar_listas(usuarios):
    migrar_archivos_antiguos(usuarios)
    listas = {}
    for u in usuarios:
        if not os.path.exists(u["lista"]):
            guardar_discos([], u["lista"])   # lista nueva y vacía: se rellena con /amestar
        lista = cargar_lista_discos(u["lista"])
        if not isinstance(lista, list):
            print(f"❌ {u['lista']} no es válido (revisa comas y comillas).")
            sys.exit(1)
        listas[u["nombre"]] = lista
    return listas


def aplicar_ordenes(usuarios, listas):
    for nombre in procesar_comandos(usuarios, listas):
        u = next(x for x in usuarios if x["nombre"] == nombre)
        guardar_discos(listas[nombre], u["lista"])
        print(f"📝 {u['lista']} actualizado con los cambios pedidos por Telegram.")


def solo_ordenes():
    """Workflow «Órdenes de Telegram»: aplica el mensaje recibido y termina (sin buscar)."""
    usuarios = cargar_usuarios()
    if not TELEGRAM_TOKEN or not usuarios:
        print("❌ Faltan los secrets TELEGRAM_TOKEN y TELEGRAM_CHAT_ID / TELEGRAM_USUARIOS.")
        sys.exit(1)
    aplicar_ordenes(usuarios, preparar_listas(usuarios))
    print("✅ Orden aplicada.")


def main():
    if "--solo-ordenes" in sys.argv:
        return solo_ordenes()
    print("Iniciando rastreo de vinilos...")
    comprobar_telegram()
    usuarios = cargar_usuarios()
    principal = usuarios[0]

    if os.environ.get("TEST_TELEGRAM") == "1":
        enviar_telegram("🧪 Mensaje de prueba del Cazador de Vinilos: Telegram funciona.",
                        chat=principal["chat"])

    listas = preparar_listas(usuarios)
    aplicar_ordenes(usuarios, listas)

    ahorro, vistos, resultados = {}, {}, {}
    for u in usuarios:
        n = u["nombre"]
        lista = listas[n]
        compras = compras_del_mes(lista)
        ahorro[n] = MODO_AHORRO and bool(compras)
        vistos[n] = cargar_vistos(u["vistos"])
        resultados[n] = {}
        print(f"👤 {n}: {sum(1 for d in lista if not d.get('comprado'))} discos buscados, "
              f"{sum(1 for d in lista if d.get('comprado'))} comprados, "
              f"{len(vistos[n])} anuncios en memoria"
              + (f", 🧘 modo ahorro ({len(compras)} compra(s) este mes)" if ahorro[n] else ""))
    callados = 0

    plan = plan_de_busqueda(usuarios, listas)
    webs = [("Wallapop", "🎵", buscar_wallapop), ("Vinted", "🛍️", buscar_vinted)]
    if DISCOGS_TOKEN:
        webs.append(("Discogs", "💿", buscar_discogs))
    print(f"Rastreando {len(plan)} discos en {', '.join(w[0] for w in webs)}...")

    try:
        for p in plan:
            item = p["item"]
            para = ", ".join(u["nombre"] for u, _ in p["quien"])
            print(f"\n🔎 {item['artista']} - {item['disco']} (≤ {item['max_precio']} €)"
                  + (f" · para: {para}" if len(usuarios) > 1 else ""))
            for web, emoji, buscar in webs:
                encontrados = sorted(buscar(item), key=lambda x: x["precio"])
                for u, suyo in p["quien"]:
                    n = u["nombre"]
                    limite = limite_de(web, suyo)
                    suyos = [r for r in encontrados
                             if 0 < r.get("precio_total", r["precio"]) <= limite]
                    if suyos:
                        fila = resultados[n].setdefault(id(suyo), {
                            "artista": suyo["artista"], "disco": suyo["disco"],
                            "max_precio": suyo["max_precio"], "ofertas": []})
                        fila["ofertas"] += [{"web": web, "titulo": r["titulo"], "precio": r["precio"],
                                             "link": r["link"]} for r in suyos[:3]]
                    nuevos = [r for r in suyos if es_nuevo(vistos[n], r)]
                    if suyos:
                        print(f"   {web}: {len(nuevos)} nuevos de {len(suyos)}"
                              + (f" para {n}" if len(usuarios) > 1 else ""))
                    for res in nuevos[:MAX_AVISOS_POR_WEB]:
                        previo = vistos[n].get(res["link"])
                        msg = formatear(web, emoji, suyo, res)
                        if previo:
                            msg = "📉 <b>¡Ha bajado de precio!</b> (antes " + f"{previo['precio']:.2f} €)\n" + msg
                        gran = es_gran_chollo(web, suyo, res)
                        if SIN_AVISOS:
                            vistos[n][res["link"]] = {"precio": res["precio"], "ts": time.time()}
                            callados += 1
                            continue
                        if ahorro[n] and not gran:
                            callados += 1   # no se marca como visto: si sigue a la venta, llegará el mes que viene
                            continue
                        if enviar_telegram(msg, silencioso=AVISOS_NORMALES_SILENCIOSOS and not gran,
                                           chat=u["chat"]):
                            vistos[n][res["link"]] = {"precio": res["precio"], "ts": time.time()}
                time.sleep(1)  # no saturar las webs
        # Lo que hay ahora a la venta, para /resultados (solo si la pasada termina entera)
        for u in usuarios:
            filas = sorted(resultados[u["nombre"]].values(),
                           key=lambda d: (_normalizar_nombre(d["artista"]), _normalizar_nombre(d["disco"])))
            for d in filas:
                d["ofertas"].sort(key=lambda o: o["precio"])
            guardar_resultados({"actualizado": ahora_madrid().strftime("%d/%m/%Y %H:%M"),
                                "discos": filas}, u["resultados"])
    finally:
        for u in usuarios:   # se guarda aunque algo falle a mitad
            guardar_vistos(vistos[u["nombre"]], u["vistos"])

    # ---- Resumen: si algo ha fallado, el workflow sale en ROJO en GitHub
    print("\n========== RESUMEN ==========")
    print(f"Mensajes enviados: {stats['ok']}  |  Fallos de Telegram: {stats['fallos_telegram']}"
          + (f"  |  Avisos normales retenidos por el modo ahorro: {callados}" if callados else ""))
    for web, errores in stats["errores_web"].items():
        print(f"{web}: {len(errores)} errores (primero: {errores[0]})")

    fallo_total = [w for w, e in stats["errores_web"].items() if plan and len(e) >= len(plan)]
    if plan and _vinted["vacias"] >= len(plan) and "Vinted" not in fallo_total:
        print("⚠️  Vinted: ninguna búsqueda ha traído anuncios (¿ha cambiado el formato de Vinted?)")
        fallo_total.append("Vinted")
    if _wallapop["bloqueado"] and "Wallapop" not in fallo_total:
        fallo_total.append("Wallapop")
    if stats["fallos_telegram"] or fallo_total:
        if fallo_total:
            enviar_telegram("⚠️ Cazador de Vinilos: no se ha podido consultar "
                            + ", ".join(fallo_total) + ". Revisa el log de GitHub Actions.",
                            chat=principal["chat"])
        sys.exit(1)


if __name__ == "__main__":
    main()

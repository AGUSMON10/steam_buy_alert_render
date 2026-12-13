"""Bot de alertas de buy orders de Steam para Render.

Versión revisada: snapshot de estado independiente, manejo más seguro del estado
compartido, validación básica de datos persistidos y long polling de Telegram sin
descartar actualizaciones pendientes al iniciar.
"""

import random
import requests
import time
import os
import threading
import re
import json
import traceback
from pathlib import Path
from flask import Flask, jsonify, request, Response, render_template_string
from datetime import datetime
import copy
from zoneinfo import ZoneInfo

ZONA_ARG = ZoneInfo("America/Argentina/Buenos_Aires")


# Log simple con flush automático, limitado a este módulo.
# No se modifica builtins.print globalmente, para no afectar librerías externas.
original_print = print

def normalizar(texto):

    texto = texto.lower()

    texto = texto.replace("★", "")

    texto = texto.replace("™", "")

    texto = re.sub(r"\s+", " ", texto)

    return texto.strip()

def es_item_valido(name):
    name = name.lower()

    blacklist = [
        "case",
        "key",
        "capsule",
        "graffiti",
        "soundtrack",
        "booster",
        "package",
        "sealed",
        "gift"
    ]

    for b in blacklist:
        if b in name:
            return False

    return True
    
def flush_print(*args, **kwargs):
    kwargs['flush'] = True
    timestamp = datetime.now().strftime("%H:%M:%S")
    original_print(f"[{timestamp}]", *args, **kwargs)

print = flush_print  # Solo afecta a este módulo; no modifica builtins globales

# Configuración desde variables de entorno
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")

# Verificar que las variables de entorno estén configuradas
if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
    print(
        "[ERROR] Faltan variables de entorno: TELEGRAM_BOT_TOKEN y/o TELEGRAM_CHAT_ID"
    )
    print(
    "Configúralas en Environment Variables / Secrets "
    "de Render."
    )
    exit(1)

# ==========================================================
# SKINS A VIGILAR
# ==========================================================
# pagado = lo que realmente pagaste por la skin
# perdida_maxima = cuánto estás dispuesto a perder en USD
#
# El bot calcula automáticamente el Buy Order necesario
# para que, después de la comisión de Steam, tu pérdida
# no supere ese valor.
#
# Steam descuenta aproximadamente 13.0434782608695%
# ==========================================================

skins_a_vigilar = {

    "★ Paracord Knife | Crimson Web (Minimal Wear)": {
        "pagado": 168.00,
        "perdida_maxima": 20.00
    },

    "★ StatTrak™ Paracord Knife | Blue Steel (Minimal Wear)": {
        "pagado": 147.00,
        "perdida_maxima": 20.00
    },

    "★ Paracord Knife | Stained (Factory New)": {
        "pagado": 117.00,
        "perdida_maxima": 12.00
    },

    "★ StatTrak™ Falchion Knife | Black Laminate (Factory New)": {
        "pagado": 154.00,
        "perdida_maxima": 8.00
    },

    "M4A4 | Asiimov (Well-Worn)": {
        "pagado": 160.00,
        "perdida_maxima": 10.00
    },

    "★ Nomad Knife | Ultraviolet (Minimal Wear)": {
        "pagado": 148.00,
        "perdida_maxima": 10.00
    },

    "★ Skeleton Knife | Stained (Field-Tested)": {
        "pagado": 155.00,
        "perdida_maxima": 0.00
    },

    "★ Bowie Knife | Slaughter (Minimal Wear)": {
        "pagado": 141.00,
        "perdida_maxima": 0.00
    },

    "★ StatTrak™ Falchion Knife | Damascus Steel (Minimal Wear)": {
        "pagado": 106.00,
        "perdida_maxima": 0.00
    },

}

# ==========================================================
# COMISIÓN STEAM
# ==========================================================

COMISION_STEAM = 0.130434782608695

# Porcentaje que realmente recibimos después de la comisión
NETO_STEAM = 1 - COMISION_STEAM

ITEM_NAME_IDS = {
    "★ Paracord Knife | Crimson Web (Minimal Wear)": 176097544,
    "★ StatTrak™ Paracord Knife | Blue Steel (Minimal Wear)": 176097689,
    "★ Paracord Knife | Stained (Factory New)": 176100379,
    "★ StatTrak™ Falchion Knife | Black Laminate (Factory New)": 176283223,
    "M4A4 | Asiimov (Well-Worn)": 3455082,
    "★ Nomad Knife | Ultraviolet (Minimal Wear)": 176506620,
    "★ Skeleton Knife | Stained (Field-Tested)": 176097693,
    "★ Bowie Knife | Slaughter (Minimal Wear)": 139873671,
    "★ StatTrak™ Falchion Knife | Damascus Steel (Minimal Wear)": 175882043,
}

notificados = {}

# Última alerta de caída acelerada por skin
alertas_caida = {}

ultimo_escaneo = None
skins_revisadas_total = 0
ciclo_numero = 0

estado_app = {
    "activo": True,
    "ultimo_escaneo": None,
    "errores": 0,
    "errores_429": 0,
    "errores_timeout": 0,
    "errores_http": 0,
    "errores_telegram": 0,
    "errores_github": 0
}

historial_diario = {}
fecha_stats = datetime.now(ZONA_ARG).date().isoformat()
ultima_fecha_resumen = None

GITHUB_LOCK = threading.Lock()
lock = threading.RLock()
STATE_FILE = "buy_bot_state.json"
price_cache = {}

# Historial real de precios obtenidos desde Steam
historial_precios = {}

# Control de guardado en GitHub
ULTIMO_GUARDADO_GITHUB = 0
INTERVALO_GUARDADO_GITHUB = 900  # 15 minutos

# =========================
# PERSISTENCIA EN GITHUB
# =========================

def guardar_estado_si_corresponde():
    global ULTIMO_GUARDADO_GITHUB

    ahora = time.time()

    if (
        ahora - ULTIMO_GUARDADO_GITHUB
        < INTERVALO_GUARDADO_GITHUB
    ):
        return False

    exito = guardar_estado()

    if exito:
        ULTIMO_GUARDADO_GITHUB = ahora

    return exito

def guardar_estado():
    global estado_app

    # Evita dos escrituras simultáneas en GitHub
    if not GITHUB_LOCK.acquire(blocking=False):
        print(
            "[GITHUB] Ya hay un guardado en progreso. "
            "Se omite este intento."
        )
        return False

    try:

        github_token = os.environ.get(
            "GITHUB_TOKEN"
        )

        github_repo = os.environ.get(
            "GITHUB_REPO"
        )

        if not github_token or not github_repo:

            print(
                "[WARN] GITHUB_TOKEN o GITHUB_REPO "
                "no configurados"
            )

            return False

        # ======================================================
        # CREAR SNAPSHOT
        # ======================================================

        with lock:

            # Snapshot independiente: json.dumps se ejecuta fuera del lock,
            # así que no debe conservar referencias a diccionarios mutables.
            estado = copy.deepcopy({
                "price_cache": price_cache,
                "notificados": notificados,
                "alertas_caida": alertas_caida,
                "ciclo_numero": ciclo_numero,
                "skins_revisadas_total": skins_revisadas_total,
                "estado_app": estado_app,
                "historial_diario": historial_diario,
                "fecha_stats": fecha_stats,
                "stats_diarias": stats_diarias,
                "historial_precios": historial_precios,
                "ultima_fecha_resumen": ultima_fecha_resumen
            })

        # ======================================================
        # SERIALIZAR
        # ======================================================

        contenido = json.dumps(
            estado,
            ensure_ascii=False,
            indent=2
        )

        import base64

        contenido_base64 = base64.b64encode(
            contenido.encode("utf-8")
        ).decode("utf-8")

        # ======================================================
        # GITHUB
        # ======================================================

        url = (
            f"https://api.github.com/repos/"
            f"{github_repo}/contents/{STATE_FILE}"
        )

        headers = {
            "Authorization": (
                f"Bearer {github_token}"
            ),
            "Accept": (
                "application/vnd.github+json"
            )
        }

        # ======================================================
        # OBTENER SHA
        # ======================================================

        response = requests.get(
            url,
            headers=headers,
            timeout=15
        )

        if response.status_code == 404:

            sha = None

        elif response.status_code == 200:

            try:
                sha = response.json().get(
                    "sha"
                )
            except Exception:

                print(
                    "[GITHUB ERROR] "
                    "Respuesta SHA inválida."
                )

                with lock:
                    estado_app["errores_github"] = (
                        estado_app.get(
                            "errores_github",
                            0
                        ) + 1
                    )

                return False

        else:

            print(
                f"[GITHUB ERROR] Error obteniendo SHA: "
                f"{response.status_code}"
            )

            with lock:
                estado_app["errores_github"] = (
                    estado_app.get(
                        "errores_github",
                        0
                    ) + 1
                )

            return False

        # ======================================================
        # PREPARAR COMMIT
        # ======================================================

        datos = {
            "message": (
                "Actualizar buy_bot_state.json"
            ),
            "content": contenido_base64
        }

        if sha:
            datos["sha"] = sha

        # ======================================================
        # GUARDAR
        # ======================================================

        response = requests.put(
            url,
            headers=headers,
            json=datos,
            timeout=15
        )

        if response.status_code in (200, 201):

            print(
                "[GITHUB] Estado guardado correctamente"
            )

            return True

        print(
            f"[GITHUB ERROR] "
            f"{response.status_code} | "
            f"{response.text[:300]}"
        )

        with lock:
            estado_app["errores_github"] = (
                estado_app.get(
                    "errores_github",
                    0
                ) + 1
            )

        return False

    except Exception as e:

        print(
            f"[GITHUB ERROR] "
            f"No se pudo guardar estado: "
            f"{type(e).__name__}: {e}"
        )

        with lock:
            estado_app["errores_github"] = (
                estado_app.get(
                    "errores_github",
                    0
                ) + 1
            )

        return False

    finally:

        GITHUB_LOCK.release()

def cargar_estado():
    global price_cache
    global historial_precios
    global notificados
    global alertas_caida
    global ciclo_numero
    global skins_revisadas_total
    global estado_app
    global historial_diario
    global fecha_stats
    global stats_diarias
    global ultima_fecha_resumen

    try:
        github_token = os.environ.get("GITHUB_TOKEN")
        github_repo = os.environ.get("GITHUB_REPO")

        if not github_token or not github_repo:
            print("[WARN] GITHUB_TOKEN o GITHUB_REPO no configurados")
            return

        url = (
            f"https://api.github.com/repos/"
            f"{github_repo}/contents/{STATE_FILE}"
        )

        headers = {
            "Authorization": f"Bearer {github_token}",
            "Accept": "application/vnd.github+json"
        }

        response = requests.get(
            url,
            headers=headers,
            timeout=15
        )

        if response.status_code == 404:
            print(
                "[GITHUB] No existe buy_bot_state.json todavía. "
                "Se creará automáticamente."
            )
            return

        if response.status_code != 200:
            
            print(
                f"[TELEGRAM] Error getUpdates: "
                f"{response.status_code} - "
                f"{response.text[:500]}"
            )
            return

        import base64

        contenido_base64 = response.json()["content"]

        contenido = base64.b64decode(
            contenido_base64
        ).decode("utf-8")

        estado = json.loads(contenido)
        if not isinstance(estado, dict):
            raise ValueError("El archivo de estado no contiene un objeto JSON")

        with lock:

            price_cache_guardado = estado.get("price_cache", {})
            price_cache = price_cache_guardado if isinstance(price_cache_guardado, dict) else {}
            historial_guardado_precios = estado.get(
                "historial_precios",
                {}
            )

            if isinstance(historial_guardado_precios, dict):
                historial_precios = historial_guardado_precios
            else:
                historial_precios = {}

            notificados_guardados = estado.get("notificados", {})
            notificados = notificados_guardados if isinstance(notificados_guardados, dict) else {}

            alertas_caida_guardadas = estado.get(
                "alertas_caida",
                {}
            )

            if isinstance(
                alertas_caida_guardadas,
                dict
            ):
                alertas_caida = alertas_caida_guardadas
            else:
                alertas_caida = {}

            try:
                ciclo_numero = max(0, int(estado.get("ciclo_numero", 0)))
            except (TypeError, ValueError):
                ciclo_numero = 0

            try:
                skins_revisadas_total = max(0, int(estado.get("skins_revisadas_total", 0)))
            except (TypeError, ValueError):
                skins_revisadas_total = 0

            estado_app_guardado = estado.get(
                "estado_app"
            )

            if isinstance(
                estado_app_guardado,
                dict
            ):
                estado_app = estado_app_guardado

            stats_diarias_guardadas = estado.get(
                "stats_diarias"
            )

            if isinstance(
                stats_diarias_guardadas,
                dict
            ):
                stats_diarias = stats_diarias_guardadas

            historial_guardado = estado.get(
                "historial_diario"
            )

            if isinstance(
                historial_guardado,
                dict
            ):
                historial_diario = historial_guardado

            fecha_stats_guardada = estado.get(
                "fecha_stats"
            )

            if fecha_stats_guardada:
                fecha_stats = fecha_stats_guardada

            ultima_fecha_guardada = estado.get(
                "ultima_fecha_resumen"
            )

            if ultima_fecha_guardada:
                ultima_fecha_resumen = ultima_fecha_guardada

        print(
            f"[GITHUB] Estado recuperado correctamente | "
            f"Cache: {len(price_cache)} skins"
        )

    except Exception as e:
        print(
            f"[GITHUB ERROR] No se pudo cargar estado: "
            f"{type(e).__name__}: {e}"
        )

CACHE_MIN_TTL = 55
CACHE_MAX_TTL = 190

failed_counts = {}
skin_errors = {}

# =========================
# ESTADÍSTICAS
# =========================

stats = {
    "requests_steam": 0,
    "requests_exitosas": 0,
    "requests_fallidas": 0,
    "cache_hits": 0,
    "alertas_enviadas": 0,
    "tiempo_consultas": 0.0
}

stats_diarias = {
    "ciclos": 0,
    "skins_revisadas": 0,
    "requests_steam": 0,
    "requests_exitosas": 0,
    "requests_fallidas": 0,
    "cache_hits": 0,
    "alertas_enviadas": 0,
    "pausas_programadas": 0
}

fecha_stats = datetime.now(ZONA_ARG).date().isoformat()
ultima_fecha_resumen = fecha_stats

# =========================
# HISTORIAL DIARIO DE SKINS
# =========================

historial_diario = {}

for skin in skins_a_vigilar:
    historial_diario[skin] = {
        "inicial": None,
        "actual": None,
        "minimo": None,
        "maximo": None,
        "consultas_steam": 0,
        "alcanzo_objetivo": False
    }

# =========================
# CONTROL GLOBAL STEAM 429
# =========================

GLOBAL_429_COUNT = 0
GLOBAL_429_PAUSE_UNTIL = 0

GLOBAL_429_THRESHOLD = 2

GLOBAL_429_PAUSE_BASE = 300
GLOBAL_429_PAUSE_MAX = 900

def steam_rate_limit_activo():
    ahora = time.time()

    if ahora < GLOBAL_429_PAUSE_UNTIL:
        restante = int(GLOBAL_429_PAUSE_UNTIL - ahora)

        print(
            f"[STEAM PAUSE] Rate limit activo | "
            f"Restan {restante}s"
        )

        return True

    return False

def registrar_429():
    global GLOBAL_429_COUNT
    global GLOBAL_429_PAUSE_UNTIL

    GLOBAL_429_COUNT += 1

    print(
        f"[STEAM 429] "
        f"Consecutivos: {GLOBAL_429_COUNT}/{GLOBAL_429_THRESHOLD}"
    )

    if GLOBAL_429_COUNT >= GLOBAL_429_THRESHOLD:

        nivel = GLOBAL_429_COUNT - GLOBAL_429_THRESHOLD

        pausa = min(
            GLOBAL_429_PAUSE_BASE * (2 ** nivel),
            GLOBAL_429_PAUSE_MAX
        )

        pausa += random.uniform(15, 45)

        GLOBAL_429_PAUSE_UNTIL = time.time() + pausa

        print(
            f"[STEAM PAUSE] "
            f"Steam está limitando. "
            f"Pausa global: {pausa:.0f}s"
        )

        GLOBAL_429_COUNT = 0

def registrar_exito_steam():
    global GLOBAL_429_COUNT

    GLOBAL_429_COUNT = 0

# ==========================================================
# CÁLCULOS DE VENTA
# ==========================================================

def obtener_datos_venta(skin_name):
    datos = skins_a_vigilar.get(skin_name)

    if not datos:
        return None

    pagado = datos["pagado"]
    perdida_maxima = datos["perdida_maxima"]

    # Dinero neto que queremos recibir como mínimo
    neto_minimo = pagado - perdida_maxima

    # Buy Order bruto necesario para recibir ese neto
    precio_objetivo = neto_minimo / NETO_STEAM

    # Precio bruto necesario para quedar exactamente empatado
    precio_break_even = pagado / NETO_STEAM

    return {
        "pagado": pagado,
        "perdida_maxima": perdida_maxima,
        "neto_minimo": neto_minimo,
        "precio_objetivo": precio_objetivo,
        "precio_break_even": precio_break_even
    }


def calcular_neto_venta(precio_buy_order):
    if precio_buy_order is None:
        return None

    return precio_buy_order * NETO_STEAM


def calcular_perdida(precio_buy_order, pagado):
    neto = calcular_neto_venta(precio_buy_order)

    if neto is None:
        return None

    return pagado - neto


def calcular_ganancia(precio_buy_order, pagado):
    neto = calcular_neto_venta(precio_buy_order)

    if neto is None:
        return None

    return neto - pagado

def calcular_ttl(buy_price, precio_objetivo):
    if buy_price is None or precio_objetivo <= 0:
        return random.uniform(
            CACHE_MIN_TTL,
            CACHE_MAX_TTL
        )

    distancia = (precio_objetivo - buy_price) / precio_objetivo

    # Buy Order ya alcanzó o superó el objetivo
    if distancia <= 0:
        return random.uniform(55, 75)

    # Hasta 5% por debajo del objetivo
    elif distancia <= 0.05:
        return random.uniform(75, 100)

    # Entre 5% y 10% por debajo
    elif distancia <= 0.10:
        return random.uniform(100, 135)

    # Entre 10% y 20% por debajo
    elif distancia <= 0.20:
        return random.uniform(135, 165)

    # Más de 20% por debajo
    else:
        return random.uniform(165, 190)

def limpiar_cache():
    ahora = time.time()

    with lock:
        keys_a_borrar = []

        for k, v in price_cache.items():

            next_refresh = v.get("next_refresh", 0)

            if next_refresh > 0 and ahora > next_refresh:
                # No borramos inmediatamente.
                # Solo eliminamos entradas muy viejas.
                timestamp = v.get("timestamp", ahora)

                if ahora - timestamp > 900:
                    keys_a_borrar.append(k)

        for k in keys_a_borrar:
            del price_cache[k]

    print(f"[CACHE CLEAN] Eliminadas {len(keys_a_borrar)} entradas")

# Crear sessions optimizadas
def crear_session():

    s = requests.Session()

    # Igual que el bot principal: fijar Steam Market en USD.
    # /market/orderbook no acepta el parámetro currency=1;
    # Steam toma la moneda desde la cookie de sesión.
    s.cookies.set(
        "steamCurrencyId",
        "1",
        domain=".steamcommunity.com",
        path="/"
    )
    s.cookies.set(
        "Steam_Language",
        "english",
        domain=".steamcommunity.com",
        path="/"
    )

    adapter = requests.adapters.HTTPAdapter(
        pool_connections=20,
        pool_maxsize=20
    )

    s.mount("http://", adapter)
    s.mount("https://", adapter)

    return s

# Una única session: las requests salen directamente por la red de Render
SESSION = crear_session()

# Headers realistas
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/121 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/120 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/119 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:122.0) Gecko/20100101 Firefox/122.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 13_0) AppleWebKit/605.1.15 Version/17.0 Safari/605.1.15"
]


def get_headers():
    return {
        "User-Agent": random.choice(USER_AGENTS),
        "Accept-Language": "en-US,en;q=0.9",
        "Accept": "application/json,text/javascript,*/*;q=0.1",
        "Referer": "https://steamcommunity.com/market/",
        "Connection": "keep-alive"
    }

# Crear app Flask para UptimeRobot
app = Flask(__name__)


# ==========================================================
# MÓDULO INDEPENDIENTE: IMPRESORA 3D
# Persistencia separada de buy_bot_state.json.
# En Render utiliza un segundo archivo en el mismo repositorio GitHub,
# sin mezclar ni sobrescribir el estado del bot de Steam.
# ==========================================================

PRINTER_STATE_FILE = os.environ.get(
    "PRINTER_STATE_FILE", "impresora_3d_state.json"
)
PRINTER_LOCK = threading.RLock()
PRINTER_GITHUB_LOCK = threading.Lock()

PRINTER_DEFAULTS = {
    "printer_name": "Bambu Lab A1 Combo",
    "multicolor_system": "AMS Lite",
    "default_material": "Bambu PLA Basic",
    "available_spools": 4,
    "electricity_watt": 95.0,
    "electricity_price_kwh": 428.17938,
    "energy_invoice": {
        "issue_date": "30/11/2026",
        "period": "Octubre/noviembre de 2026",
        "consumption_kwh": 500,
        "energy_amount": 214089.69,
        "fixed_charge": 8836.23,
        "renewable_energy_levy": 461.62,
        "municipal_airspace": 5308.01,
        "public_lighting": 10205.80,
        "burial_subscription": 16800.00,
        "invoice_total": 246865.12
    },
    "filament_price_kg": 25000.0,
    "filaments": [
        {
            "id": "fil-01",
            "brand": "Bambu Lab",
            "material": "PLA Lite",
            "color": "Negro",
            "weight_g": 1000,
            "price_paid": 30504,
            "price_per_kg": 30504,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-02",
            "brand": "Bambu Lab",
            "material": "PLA Lite",
            "color": "Azul",
            "weight_g": 1000,
            "price_paid": 30504,
            "price_per_kg": 30504,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-03",
            "brand": "Bambu Lab",
            "material": "PLA Lite",
            "color": "Amarillo",
            "weight_g": 1000,
            "price_paid": 25800,
            "price_per_kg": 25800,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-04",
            "brand": "Bambu Lab",
            "material": "PLA Lite",
            "color": "Gris",
            "weight_g": 1000,
            "price_paid": 25800,
            "price_per_kg": 25800,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-05",
            "brand": "Bambu Lab",
            "material": "PLA Lite",
            "color": "Rojo",
            "weight_g": 1000,
            "price_paid": 25800,
            "price_per_kg": 25800,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-06",
            "brand": "Bambu Lab",
            "material": "PLA Lite",
            "color": "Blanco",
            "weight_g": 1000,
            "price_paid": 24500,
            "price_per_kg": 24500,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-07",
            "brand": "Bambu Lab",
            "material": "PLA Lite",
            "color": "Celeste",
            "weight_g": 1000,
            "price_paid": 24500,
            "price_per_kg": 24500,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-08",
            "brand": "Bambu Lab",
            "material": "PLA Lite",
            "color": "Naranja",
            "weight_g": 1000,
            "price_paid": 19676,
            "price_per_kg": 19676,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-09",
            "brand": "Bambu Lab",
            "material": "PLA Lite",
            "color": "Piel Beige",
            "weight_g": 1000,
            "price_paid": 23567,
            "price_per_kg": 23567,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-10",
            "brand": "Elegoo",
            "material": "PLA",
            "color": "Cobre",
            "weight_g": 1000,
            "price_paid": 25800,
            "price_per_kg": 25800,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-11",
            "brand": "Elegoo",
            "material": "PLA",
            "color": "Verde Oceano",
            "weight_g": 1000,
            "price_paid": 19704,
            "price_per_kg": 19704,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-12",
            "brand": "Elegoo",
            "material": "PLA",
            "color": "Azul Galáctico",
            "weight_g": 1000,
            "price_paid": 34869,
            "price_per_kg": 34869,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-13",
            "brand": "Elegoo",
            "material": "PLA",
            "color": "Rosa Coral",
            "weight_g": 1000,
            "price_paid": 31800,
            "price_per_kg": 31800,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-14",
            "brand": "Elegoo",
            "material": "PLA",
            "color": "Bicolor Verde/Rojo",
            "weight_g": 1000,
            "price_paid": 36875,
            "price_per_kg": 36875,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-15",
            "brand": "Elegoo",
            "material": "PLA",
            "color": "Dorado",
            "weight_g": 1000,
            "price_paid": 35319,
            "price_per_kg": 35319,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-16",
            "brand": "Elegoo",
            "material": "PLA",
            "color": "Verde Menta",
            "weight_g": 1000,
            "price_paid": 25444,
            "price_per_kg": 25444,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-17",
            "brand": "Elegoo",
            "material": "PLA",
            "color": "Bicolor Negro/Violeta",
            "weight_g": 1000,
            "price_paid": 35319,
            "price_per_kg": 35319,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-18",
            "brand": "Elegoo",
            "material": "PLA",
            "color": "Translúcido Natural",
            "weight_g": 1000,
            "price_paid": 24564,
            "price_per_kg": 24564,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-19",
            "brand": "Elegoo",
            "material": "PLA",
            "color": "Púrpura",
            "weight_g": 1000,
            "price_paid": 23898,
            "price_per_kg": 23898,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-20",
            "brand": "Elegoo",
            "material": "PLA",
            "color": "Madera",
            "weight_g": 1000,
            "price_paid": 23898,
            "price_per_kg": 23898,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-21",
            "brand": "W3D",
            "material": "PLA",
            "color": "Rainbow",
            "weight_g": 1000,
            "price_paid": 42334,
            "price_per_kg": 42334,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-22",
            "brand": "Grilon3",
            "material": "PLA",
            "color": "Dulce de Leche",
            "weight_g": 1000,
            "price_paid": 22377,
            "price_per_kg": 22377,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-23",
            "brand": "Grilon3",
            "material": "PLA",
            "color": "Gris Plata",
            "weight_g": 1000,
            "price_paid": 27000,
            "price_per_kg": 27000,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-24",
            "brand": "Grilon3",
            "material": "PLA",
            "color": "Salmón",
            "weight_g": 1000,
            "price_paid": 27000,
            "price_per_kg": 27000,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-25",
            "brand": "Grilon3",
            "material": "PLA",
            "color": "Blanco",
            "weight_g": 1000,
            "price_paid": 27000,
            "price_per_kg": 27000,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-26",
            "brand": "Grilon3",
            "material": "PLA",
            "color": "Negro",
            "weight_g": 1000,
            "price_paid": 27000,
            "price_per_kg": 27000,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        },
        {
            "id": "fil-27",
            "brand": "Printalot",
            "material": "PLA",
            "color": "Verde Militar",
            "weight_g": 1000,
            "price_paid": 27500,
            "price_per_kg": 27500,
            "source": "Mercado Libre (precio final con cupón)",
            "active": True
        }
    ],
    "printer_replacement_value": 150000.0,
    "printer_lifetime_hours": 4320.0,
    "waste_percent": 5.0,
    "sale_multiplier": 3.5,
    "seller_sale_multiplier": 4.2,
    "sale_commission_percent": 13.79
}

printer_state = {
    "config": copy.deepcopy(PRINTER_DEFAULTS),
    "jobs": [],
    "bundles": [],
    "sales": []
}


def _printer_github_settings():
    return (
        os.environ.get("GITHUB_TOKEN"),
        os.environ.get("GITHUB_REPO")
    )


def _printer_github_url(repo):
    return (
        f"https://api.github.com/repos/{repo}/contents/"
        f"{PRINTER_STATE_FILE}"
    )


def _printer_load_state():
    """Carga un archivo GitHub independiente; local JSON como fallback de desarrollo."""
    token, repo = _printer_github_settings()
    if token and repo:
        try:
            response = requests.get(
                _printer_github_url(repo),
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json"
                },
                timeout=15
            )
            if response.status_code == 404:
                print("[IMPRESORA] Aún no existe el estado en GitHub; se inicializará.")
                _printer_save_state()
                return
            response.raise_for_status()
            import base64
            payload = response.json()
            raw = base64.b64decode(payload["content"]).decode("utf-8")
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                with PRINTER_LOCK:
                    cfg = loaded.get("config")
                    jobs = loaded.get("jobs")
                    if isinstance(cfg, dict):
                        merged = copy.deepcopy(PRINTER_DEFAULTS)
                        merged.update(cfg)
                        # Migración del esquema anterior: elimina el porcentaje fijo y usa 3.5x/4x.
                        if "seller_sale_multiplier" not in cfg:
                            merged["sale_multiplier"] = 3.5
                            merged["seller_sale_multiplier"] = 4.2
                        printer_state["config"] = merged
                    if isinstance(jobs, list):
                        printer_state["jobs"] = jobs
                    bundles = loaded.get("bundles", [])
                    printer_state["bundles"] = bundles if isinstance(bundles, list) else []
                    sales = loaded.get("sales", [])
                    printer_state["sales"] = sales if isinstance(sales, list) else []
            print(
                f"[IMPRESORA] Estado recuperado desde GitHub | "
                f"Trabajos: {len(printer_state['jobs'])}"
            )
            return
        except Exception as exc:
            print(
                f"[IMPRESORA ERROR] No se pudo cargar GitHub: "
                f"{type(exc).__name__}: {exc}"
            )
            # No se reemplaza un estado remoto con uno vacío ante un error.
            return

    local_path = Path(__file__).with_name("impresora_3d_local.json")
    if local_path.exists():
        try:
            loaded = json.loads(local_path.read_text(encoding="utf-8"))
            with PRINTER_LOCK:
                if isinstance(loaded.get("config"), dict):
                    merged = copy.deepcopy(PRINTER_DEFAULTS)
                    merged.update(loaded["config"])
                    if "seller_sale_multiplier" not in loaded["config"]:
                        merged["sale_multiplier"] = 3.5
                        merged["seller_sale_multiplier"] = 4.2
                    printer_state["config"] = merged
                if isinstance(loaded.get("jobs"), list):
                    printer_state["jobs"] = loaded["jobs"]
                bundles = loaded.get("bundles", [])
                printer_state["bundles"] = bundles if isinstance(bundles, list) else []
                sales = loaded.get("sales", [])
                printer_state["sales"] = sales if isinstance(sales, list) else []
            print("[IMPRESORA] Estado local recuperado.")
        except Exception as exc:
            print(f"[IMPRESORA ERROR] Estado local inválido: {exc}")
    else:
        print(
            "[IMPRESORA WARN] GITHUB_TOKEN/GITHUB_REPO no configurados. "
            "Se usará JSON local (no persistente en despliegues efímeros de Render)."
        )


def _printer_save_state():
    """Guarda snapshot en impresora_3d_state.json, separado del archivo de Steam."""
    PRINTER_GITHUB_LOCK.acquire()
    try:
        with PRINTER_LOCK:
            snapshot = copy.deepcopy(printer_state)
        content = json.dumps(snapshot, ensure_ascii=False, indent=2)
        token, repo = _printer_github_settings()

        if token and repo:
            import base64
            url = _printer_github_url(repo)
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json"
            }
            current = requests.get(url, headers=headers, timeout=15)
            if current.status_code == 404:
                sha = None
            else:
                current.raise_for_status()
                sha = current.json().get("sha")
            body = {
                "message": "Actualizar datos independientes de Impresora 3D",
                "content": base64.b64encode(
                    content.encode("utf-8")
                ).decode("utf-8")
            }
            if sha:
                body["sha"] = sha
            saved = requests.put(
                url, headers=headers, json=body, timeout=15
            )
            saved.raise_for_status()
            print("[IMPRESORA] Estado guardado en GitHub.")
            return True

        local_path = Path(__file__).with_name("impresora_3d_local.json")
        temp_path = local_path.with_suffix(".json.tmp")
        temp_path.write_text(content, encoding="utf-8")
        temp_path.replace(local_path)
        return True
    except Exception as exc:
        print(
            f"[IMPRESORA ERROR] No se pudo guardar: "
            f"{type(exc).__name__}: {exc}"
        )
        return False
    finally:
        PRINTER_GITHUB_LOCK.release()


def _printer_number(value, field, minimum=0, maximum=100000000):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"El campo '{field}' debe ser numérico.")
    if not (minimum <= number <= maximum):
        raise ValueError(f"El campo '{field}' está fuera del rango permitido.")
    return number


def _printer_calculate(data, config):
    usages = data.get("filament_usages")
    breakdown = []
    if usages is not None:
        if not isinstance(usages, list) or not 1 <= len(usages) <= 4:
            raise ValueError("Elegí entre 1 y 4 filamentos.")
        catalog = {
            str(item.get("id")): item
            for item in config.get("filaments", [])
            if isinstance(item, dict) and item.get("active", True)
        }
        for usage in usages:
            if not isinstance(usage, dict):
                raise ValueError("Hay un filamento seleccionado inválido.")
            filament = catalog.get(str(usage.get("filament_id", "")))
            if not filament:
                raise ValueError("Uno de los filamentos seleccionados ya no está disponible.")
            grams_used = _printer_number(usage.get("grams"), "gramos de filamento", 0.01, 100000)
            price = _printer_number(filament.get("price_per_kg", filament.get("price_paid")), "precio del filamento", 0, 100000000)
            cost = grams_used / 1000.0 * price
            breakdown.append({
                "filament_id": filament["id"],
                "brand": str(filament.get("brand", "")),
                "material": str(filament.get("material", "")),
                "color": str(filament.get("color", "")),
                "name": f'{filament.get("brand", "")} {filament.get("material", "")} {filament.get("color", "")}'.strip(),
                "grams": grams_used,
                "price_per_kg": price,
                "material_cost": round(cost, 2)
            })
        grams = sum(item["grams"] for item in breakdown)
        material_cost = sum(item["material_cost"] for item in breakdown)
        roll_price = 0
    else:
        grams = _printer_number(data.get("grams"), "gramos", 0.01, 100000)
        roll_price = _printer_number(data.get("roll_price", config["filament_price_kg"]), "precio del rollo", 0, 100000000)
        material_cost = grams / 1000.0 * roll_price

    hours = _printer_number(data.get("hours", 0), "horas", 0, 100000)
    minutes = _printer_number(data.get("minutes", 0), "minutos", 0, 59.99)
    extra = _printer_number(data.get("extra_cost", 0), "gastos adicionales", 0)
    watt = _printer_number(config["electricity_watt"], "consumo eléctrico", 0, 100000)
    energy_price = _printer_number(config["electricity_price_kwh"], "precio kWh", 0, 100000000)
    lifetime = _printer_number(config["printer_lifetime_hours"], "vida útil", 0.01, 10000000)
    replacement = _printer_number(config["printer_replacement_value"], "valor de reposición", 0, 1000000000)
    waste = _printer_number(config["waste_percent"], "desperdicio", 0, 100)
    multiplier = _printer_number(config["sale_multiplier"], "multiplicador propio", 0, 1000)
    seller_multiplier = _printer_number(config.get("seller_sale_multiplier", 4.0), "multiplicador del vendedor", 0, 1000)
    if seller_multiplier < multiplier:
        raise ValueError("El multiplicador del vendedor debe ser igual o mayor al propio.")

    total_hours = hours + minutes / 60.0
    electricity_cost = (watt / 1000.0) * total_hours * energy_price
    wear_cost = (replacement / lifetime) * total_hours
    waste_cost = (material_cost + electricity_cost + wear_cost) * waste / 100.0
    manufacturing_cost = (
        material_cost + electricity_cost + wear_cost + waste_cost + extra
    )
    suggested_price = manufacturing_cost * multiplier if manufacturing_cost > 0 else 0.0
    seller_price = manufacturing_cost * seller_multiplier if manufacturing_cost > 0 else 0.0
    seller_commission = max(0.0, seller_price - suggested_price)
    estimated_profit = suggested_price - manufacturing_cost

    return {
        "filament_usages": breakdown,
        "total_grams": round(grams, 2),
        "material_cost": round(material_cost, 2),
        "electricity_cost": round(electricity_cost, 2),
        "wear_cost": round(wear_cost, 2),
        "waste_cost": round(waste_cost, 2),
        "extra_cost": round(extra, 2),
        "total_cost": round(manufacturing_cost, 2),
        "suggested_price": round(suggested_price, 2),
        "own_sale_price": round(suggested_price, 2),
        "seller_sale_price": round(seller_price, 2),
        "seller_commission": round(seller_commission, 2),
        "own_multiplier": multiplier,
        "seller_multiplier": seller_multiplier,
        "estimated_profit": round(estimated_profit, 2),
        "total_hours": round(total_hours, 4),
        "effective_watt": watt,
        "energy_price_kwh": energy_price
    }


@app.route("/api/impresora/bundles", methods=["POST"])
def api_impresora_create_bundle():
    if not _dashboard_auth_ok():
        return _dashboard_unauthorized()
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    job_ids = data.get("job_ids")
    quantities = data.get("quantities") or {}
    if not name:
        return jsonify({"error": "Poné un nombre para el conjunto."}), 400
    if not isinstance(job_ids, list) or len(job_ids) < 1:
        return jsonify({"error": "Seleccioná al menos un producto para el presupuesto."}), 400
    normalized_ids = list(dict.fromkeys(map(str, job_ids)))
    try:
        normalized_quantities = {job_id: int(quantities.get(job_id, 1)) for job_id in normalized_ids}
        if any(qty < 1 or qty > 100 for qty in normalized_quantities.values()):
            raise ValueError("quantity out of range")
    except (TypeError, ValueError):
        return jsonify({"error": "La cantidad debe ser un número entero entre 1 y 100."}), 400
    with PRINTER_LOCK:
        selected = [j for j in printer_state["jobs"] if j.get("id") in set(normalized_ids)]
        if len(selected) != len(normalized_ids):
            return jsonify({"error": "Una o más impresiones ya no están disponibles."}), 404
        bundle = {
            "id": str(__import__("uuid").uuid4()),
            "name": name,
            "date": datetime.now(ZONA_ARG).date().isoformat(),
            "job_ids": [j["id"] for j in selected],
            "quantities": normalized_quantities
        }
        printer_state["bundles"].append(bundle)
    if not _printer_save_state():
        with PRINTER_LOCK:
            printer_state["bundles"] = [b for b in printer_state["bundles"] if b.get("id") != bundle["id"]]
        return jsonify({"error": "No se pudo guardar el conjunto."}), 503
    return jsonify({"ok": True, "bundle": bundle})


@app.route("/api/impresora/bundles/<bundle_id>", methods=["DELETE"])
def api_impresora_delete_bundle(bundle_id):
    if not _dashboard_auth_ok():
        return _dashboard_unauthorized()
    with PRINTER_LOCK:
        previous = copy.deepcopy(printer_state["bundles"])
        bundle = next((b for b in printer_state["bundles"] if b.get("id") == bundle_id), None)
        if not bundle:
            return jsonify({"error": "No se encontró el conjunto."}), 404
        printer_state["bundles"] = [b for b in printer_state["bundles"] if b.get("id") != bundle_id]
    if not _printer_save_state():
        with PRINTER_LOCK:
            printer_state["bundles"] = previous
        return jsonify({"error": "No se pudo modificar el conjunto."}), 503
    return jsonify({"ok": True})


@app.route("/api/impresora", methods=["GET"])
def api_impresora_get():
    if not _dashboard_auth_ok():
        return _dashboard_unauthorized()
    with PRINTER_LOCK:
        snapshot = copy.deepcopy(printer_state)
        snapshot.setdefault("bundles", [])
        snapshot.setdefault("sales", [])
        return jsonify(snapshot)


@app.route("/api/impresora/sales", methods=["POST"])
def api_impresora_add_sale():
    if not _dashboard_auth_ok():
        return _dashboard_unauthorized()
    data = request.get_json(silent=True) or {}
    channel = str(data.get("sale_channel", "own"))
    source_type = str(data.get("source_type", "job"))
    source_id = str(data.get("source_id", ""))
    if channel not in ("own", "seller"):
        return jsonify({"error": "Elegí venta propia o por tercero."}), 400
    if source_type not in ("job", "bundle") or not source_id:
        return jsonify({"error": "Elegí una pieza o un combo."}), 400
    try:
        quantity = int(data.get("quantity", 1))
        if quantity < 1 or quantity > 100:
            raise ValueError("La cantidad debe estar entre 1 y 100.")
        customer_price = _printer_number(
            data.get("customer_price"), "valor real vendido", 0, 1000000000
        )
        if channel == "own":
            received_amount = customer_price
        else:
            received_amount = _printer_number(
                data.get("received_amount"), "importe que recibís vos", 0, 1000000000
            )
            if received_amount > customer_price:
                raise ValueError("Lo que recibís vos no puede superar el precio final al cliente.")
        with PRINTER_LOCK:
            jobs_by_id = {str(j.get("id")): copy.deepcopy(j) for j in printer_state["jobs"]}
            bundles = copy.deepcopy(printer_state.get("bundles", []))
        if source_type == "job":
            job = jobs_by_id.get(source_id)
            if not job:
                return jsonify({"error": "No se encontró la pieza seleccionada."}), 404
            lines = [{"job_id": source_id, "name": job.get("name", "Pieza"), "quantity": quantity}]
        else:
            bundle = next((b for b in bundles if str(b.get("id")) == source_id), None)
            if not bundle:
                return jsonify({"error": "No se encontró el combo seleccionado."}), 404
            lines = []
            for job_id in bundle.get("job_ids", []):
                job = jobs_by_id.get(str(job_id))
                if not job:
                    raise ValueError("El combo contiene una pieza que ya no está disponible.")
                qty = int((bundle.get("quantities") or {}).get(str(job_id), 1))
                lines.append({"job_id": str(job_id), "name": job.get("name", "Pieza"), "quantity": qty})
        material_cost = electricity_cost = wear_cost = waste_cost = extra_cost = 0.0
        total_cost = grams = total_hours = 0.0
        snapshots = []
        for line in lines:
            job = jobs_by_id[line["job_id"]]
            qty = line["quantity"] * (quantity if source_type == "bundle" else 1)
            for key in ("material_cost", "electricity_cost", "wear_cost", "waste_cost", "extra_cost", "total_cost", "grams", "total_hours"):
                value = float(job.get(key, 0) or 0) * qty
                if key == "material_cost": material_cost += value
                elif key == "electricity_cost": electricity_cost += value
                elif key == "wear_cost": wear_cost += value
                elif key == "waste_cost": waste_cost += value
                elif key == "extra_cost": extra_cost += value
                elif key == "total_cost": total_cost += value
                elif key == "grams": grams += value
                elif key == "total_hours": total_hours += value
            snapshots.append({
                "job_id": line["job_id"], "name": line["name"], "quantity": qty,
                "unit_cost": round(float(job.get("total_cost", 0) or 0), 2),
                "unit_grams": round(float(job.get("grams", 0) or 0), 2),
                "unit_hours": round(float(job.get("total_hours", 0) or 0), 4)
            })
        user_profit = round(received_amount - total_cost, 2)
        seller_profit = round(customer_price - received_amount, 2) if channel == "seller" else 0.0
        sale = {
            "id": str(__import__("uuid").uuid4()),
            "date": str(data.get("date") or datetime.now(ZONA_ARG).date().isoformat()),
            "source_type": source_type,
            "source_name": str(data.get("source_name") or ("Combo" if source_type == "bundle" else snapshots[0]["name"])),
            "sale_channel": channel,
            "quantity": quantity if source_type == "job" else 1,
            "customer_price": round(customer_price, 2),
            "received_amount": round(received_amount, 2),
            "material_cost": round(material_cost, 2),
            "electricity_cost": round(electricity_cost, 2),
            "wear_cost": round(wear_cost, 2),
            "waste_cost": round(waste_cost, 2),
            "extra_cost": round(extra_cost, 2),
            "total_cost": round(total_cost, 2),
            "grams": round(grams, 2),
            "total_hours": round(total_hours, 4),
            "user_profit": user_profit,
            "seller_profit": seller_profit,
            "notes": str(data.get("notes", "")).strip()[:500],
            "items": snapshots
        }
        with PRINTER_LOCK:
            printer_state.setdefault("sales", []).append(sale)
        if not _printer_save_state():
            with PRINTER_LOCK:
                printer_state["sales"] = [x for x in printer_state.get("sales", []) if x.get("id") != sale["id"]]
            return jsonify({"error": "No se pudo guardar la venta. Revisá GitHub/Render."}), 503
        return jsonify({"ok": True, "sale": sale})
    except (ValueError, TypeError, KeyError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/impresora/sales/<sale_id>", methods=["DELETE"])
def api_impresora_delete_sale(sale_id):
    if not _dashboard_auth_ok():
        return _dashboard_unauthorized()
    with PRINTER_LOCK:
        sales = printer_state.setdefault("sales", [])
        index = next((i for i, item in enumerate(sales) if item.get("id") == sale_id), None)
        if index is None:
            return jsonify({"error": "No se encontró la venta."}), 404
        previous = sales.pop(index)
    if not _printer_save_state():
        with PRINTER_LOCK:
            printer_state.setdefault("sales", []).insert(index, previous)
        return jsonify({"error": "No se pudo eliminar la venta."}), 503
    return jsonify({"ok": True})


@app.route("/api/impresora/config", methods=["POST"])
def api_impresora_config():
    if not _dashboard_auth_ok():
        return _dashboard_unauthorized()
    data = request.get_json(silent=True) or {}
    allowed = set(PRINTER_DEFAULTS.keys())
    try:
        updated = {}
        for key in allowed:
            if key in data:
                updated[key] = data[key]
        numeric_limits = {
            "available_spools": (0, 1000),
            "electricity_watt": (0, 100000),
            "electricity_price_kwh": (0, 100000000),
            "filament_price_kg": (0, 100000000),
            "printer_replacement_value": (0, 1000000000),
            "printer_lifetime_hours": (0.01, 10000000),
            "waste_percent": (0, 100),
            "sale_multiplier": (0, 1000),
            "seller_sale_multiplier": (0, 1000),
            "sale_commission_percent": (0, 99.99)
        }
        for key, (low, high) in numeric_limits.items():
            if key in updated:
                updated[key] = _printer_number(updated[key], key, low, high)
        with PRINTER_LOCK:
            effective_own = updated.get("sale_multiplier", printer_state["config"].get("sale_multiplier", 3.5))
            effective_seller = updated.get("seller_sale_multiplier", printer_state["config"].get("seller_sale_multiplier", 4.0))
        if effective_seller < effective_own:
            raise ValueError("El multiplicador del vendedor debe ser igual o mayor al propio.")
        if "energy_invoice" in updated:
            if not isinstance(updated["energy_invoice"], dict):
                raise ValueError("Los datos de la factura no son válidos.")
            invoice = copy.deepcopy(PRINTER_DEFAULTS["energy_invoice"])
            invoice.update(updated["energy_invoice"])
            updated["energy_invoice"] = invoice
        with PRINTER_LOCK:
            previous_config = copy.deepcopy(printer_state["config"])
            printer_state["config"].update(updated)
        if not _printer_save_state():
            with PRINTER_LOCK:
                printer_state["config"] = previous_config
            return jsonify({"error": "No se pudo persistir la configuración."}), 503
        return jsonify({"ok": True, "config": printer_state["config"]})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/impresora/jobs", methods=["POST"])
def api_impresora_add_job():
    if not _dashboard_auth_ok():
        return _dashboard_unauthorized()
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    material = str(data.get("material", "")).strip()
    if not name:
        return jsonify({"error": "Ingresá el nombre de la pieza."}), 400
    with PRINTER_LOCK:
        config = copy.deepcopy(printer_state["config"])
    try:
        costs = _printer_calculate(data, config)
        sale_price_raw = data.get("sale_price")
        sale_price = None
        profit = None
        if sale_price_raw not in (None, ""):
            sale_price = _printer_number(sale_price_raw, "precio de venta", 0)
            sale_channel = str(data.get("sale_channel", "own"))
            if sale_channel not in ("own", "seller"):
                raise ValueError("Elegí si fue venta propia o por vendedor.")
            commission_amount = costs["seller_commission"] if sale_channel == "seller" else 0.0
            profit = round(sale_price - commission_amount - costs["total_cost"], 2)
        job = {
            "id": str(__import__("uuid").uuid4()),
            "name": name,
            "date": str(data.get("date") or datetime.now(ZONA_ARG).date().isoformat()),
            "material": " + ".join(dict.fromkeys(x["material"] for x in costs.get("filament_usages", []))) if costs.get("filament_usages") else material,
            "brand": " + ".join(dict.fromkeys(x["brand"] for x in costs.get("filament_usages", []))) if costs.get("filament_usages") else str(data.get("brand", "")).strip(),
            "grams": float(costs["total_grams"]) if "total_grams" in costs else float(data["grams"]),
            "hours": float(data.get("hours", 0)),
            "minutes": float(data.get("minutes", 0)),
            "roll_price": float(data.get("roll_price", config["filament_price_kg"])),
            "extra_cost": float(data.get("extra_cost", 0)),
            "sale_price": sale_price,
            "sale_channel": sale_channel if sale_price is not None else None,
            "sale_commission_amount": commission_amount if sale_price is not None else 0.0,
            "profit": profit,
            **costs
        }
        with PRINTER_LOCK:
            printer_state["jobs"].append(job)
        if not _printer_save_state():
            with PRINTER_LOCK:
                printer_state["jobs"] = [
                    x for x in printer_state["jobs"] if x.get("id") != job["id"]
                ]
            return jsonify({"error": "No se pudo guardar el trabajo. Revisá GitHub/Render."}), 503
        return jsonify({"ok": True, "job": job})
    except (ValueError, KeyError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/impresora/jobs/<job_id>", methods=["PUT", "DELETE"])
def api_impresora_edit_job(job_id):
    if not _dashboard_auth_ok():
        return _dashboard_unauthorized()
    with PRINTER_LOCK:
        index = next(
            (i for i, item in enumerate(printer_state["jobs"]) if item.get("id") == job_id),
            None
        )
        if index is None:
            return jsonify({"error": "No se encontró el trabajo."}), 404
        previous = copy.deepcopy(printer_state["jobs"][index])
        config = copy.deepcopy(printer_state["config"])
    if request.method == "DELETE":
        with PRINTER_LOCK:
            del printer_state["jobs"][index]
        if not _printer_save_state():
            with PRINTER_LOCK:
                printer_state["jobs"].insert(index, previous)
            return jsonify({"error": "No se pudo guardar la eliminación."}), 503
        return jsonify({"ok": True})
    data = request.get_json(silent=True) or {}
    merged = {**previous, **data}
    if not str(merged.get("name", "")).strip():
        return jsonify({"error": "El nombre es obligatorio."}), 400
    try:
        costs = _printer_calculate(merged, config)
        sale_price = None
        profit = None
        if merged.get("sale_price") not in (None, ""):
            sale_price = _printer_number(merged["sale_price"], "precio de venta", 0)
            sale_channel = str(merged.get("sale_channel", "own"))
            if sale_channel not in ("own", "seller"):
                raise ValueError("Elegí si fue venta propia o por vendedor.")
            commission_amount = costs["seller_commission"] if sale_channel == "seller" else 0.0
            profit = round(sale_price - commission_amount - costs["total_cost"], 2)
        updated = {
            **merged,
            "name": str(merged["name"]).strip(),
            "material": str(merged["material"]).strip(),
            "grams": float(costs.get("total_grams", merged.get("grams", 0))),
            "hours": float(merged.get("hours", 0)),
            "minutes": float(merged.get("minutes", 0)),
            "sale_price": sale_price,
            "sale_channel": sale_channel if sale_price is not None else None,
            "sale_commission_amount": commission_amount if sale_price is not None else 0.0,
            "profit": profit,
            **costs
        }
        with PRINTER_LOCK:
            printer_state["jobs"][index] = updated
        if not _printer_save_state():
            with PRINTER_LOCK:
                printer_state["jobs"][index] = previous
            return jsonify({"error": "No se pudo guardar la edición."}), 503
        return jsonify({"ok": True, "job": updated})
    except (ValueError, KeyError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400



@app.route("/")
def home():
    """Endpoint para UptimeRobot"""
    return jsonify({
        "status": "ok",
        "mensaje": "Steam Alert Bot está activo",
        "ultimo_escaneo": estado_app["ultimo_escaneo"],
        "errores": estado_app["errores"],
        "timestamp": datetime.now().isoformat()
    })

@app.route('/status')
def status():
    """Endpoint detallado de estado"""
    with lock:
        snapshot = {
            "activo": estado_app.get("activo", False),
            "ultimo_escaneo": estado_app.get("ultimo_escaneo"),
            "errores_totales": estado_app.get("errores", 0),
            "items_vigilados": len(skins_a_vigilar),
            "notificaciones_enviadas": len(notificados)
        }
    return jsonify(snapshot)


# ==========================================================
# DASHBOARD WEB + API DE DATOS
# ==========================================================
# Seguridad opcional recomendada en Render:
# DASHBOARD_USERNAME y DASHBOARD_PASSWORD como variables secretas.
# Si ambas existen, /dashboard y /api/dashboard requieren Basic Auth.

DASHBOARD_HTML = (
    Path(__file__).with_name("dashboard.html").read_text(encoding="utf-8")
)


def _dashboard_auth_ok():
    """Basic Auth opcional para no exponer el panel si se configura en Render."""
    username = os.environ.get("DASHBOARD_USERNAME")
    password = os.environ.get("DASHBOARD_PASSWORD")
    if not username or not password:
        return True
    auth = request.authorization
    return bool(auth and auth.username == username and auth.password == password)


def _dashboard_unauthorized():
    return Response(
        "Autenticación requerida para el dashboard.",
        401,
        {"WWW-Authenticate": 'Basic realm="Steam Watch Dashboard"'}
    )


@app.route("/dashboard")
def dashboard():
    if not _dashboard_auth_ok():
        return _dashboard_unauthorized()
    return render_template_string(DASHBOARD_HTML)


def calcular_prioridad_oportunidad(current, target, timestamp, history, now=None):
    """Score orientativo 0-100 con datos ya existentes; no realiza requests externos."""
    now = now or time.time()
    if current is None or target is None or float(target or 0) <= 0:
        return {"score": 0, "label": "Sin datos"}

    # Proximidad al objetivo: el precio actual se compara contra el objetivo configurado.
    gap = (float(target) - float(current)) / float(target)
    if gap <= 0:
        proximity = 50
    else:
        proximity = max(0, 50 * (1 - min(gap, 0.25) / 0.25))

    # Tendencia basada exclusivamente en puntos ya registrados (sin consultas adicionales).
    trend = 0
    valid = []
    for point in (history or [])[-4:]:
        try:
            p = float(point.get("precio"))
            ts = float(point.get("timestamp"))
            if p > 0 and now - ts <= 48 * 3600:
                valid.append((ts, p))
        except (AttributeError, TypeError, ValueError):
            pass
    if len(valid) >= 2 and valid[0][1] > 0:
        change_pct = (valid[-1][1] - valid[0][1]) / valid[0][1] * 100
        # Una caída reciente sube prioridad para vigilar; una subida la reduce levemente.
        trend = max(-10, min(15, -change_pct * 2))

    age = max(0, now - float(timestamp)) if timestamp else None
    freshness = 20 if age is not None and age <= 180 else 12 if age is not None and age <= 600 else 4 if age is not None and age <= 1800 else 0
    score = int(round(max(0, min(100, proximity + 15 + trend + freshness))))
    label = "Alta" if score >= 75 else "Media" if score >= 45 else "Baja"
    return {"score": score, "label": label}


@app.route("/api/dashboard")
def api_dashboard():
    if not _dashboard_auth_ok():
        return _dashboard_unauthorized()

    with lock:
        skins = []
        now = time.time()
        for skin_name, config in skins_a_vigilar.items():
            sale = obtener_datos_venta(skin_name) or {}
            cache = copy.deepcopy(price_cache.get(skin_name, {}))
            daily = copy.deepcopy(historial_diario.get(skin_name, {}))
            hist = copy.deepcopy(historial_precios.get(skin_name, []))
            current = cache.get("buy_price")
            try:
                current = float(current) if current is not None else None
            except (TypeError, ValueError):
                current = None
            net = calcular_neto_venta(current) if current is not None else None
            pnl = net - float(config["pagado"]) if net is not None else None
            target = sale.get("precio_objetivo")
            timestamp = cache.get("timestamp") or cache.get("updated_at")
            if timestamp is None and cache.get("next_refresh") is not None:
                # El TTL permite mostrar si está vencida, pero no inventar hora exacta.
                timestamp = cache.get("next_refresh") - CACHE_MIN_TTL
            day_min = daily.get("minimo")
            day_max = daily.get("maximo")
            daily_change = None
            initial = daily.get("inicial")
            if current is not None and initial not in (None, 0):
                daily_change = (current - float(initial)) / float(initial) * 100
            ttl = cache.get("next_refresh")
            prioridad = calcular_prioridad_oportunidad(
                current, target, timestamp, hist, now
            )
            age_seconds = max(0, int(now - float(timestamp))) if timestamp else None
            skins.append({
                "skin": skin_name,
                "opportunity_score": prioridad["score"],
                "opportunity_label": prioridad["label"],
                "age_seconds": age_seconds,
                "paid": float(config["pagado"]),
                "loss_limit": float(config["perdida_maxima"]),
                "target": target,
                "break_even": sale.get("precio_break_even"),
                "current": current,
                "net": net,
                "pnl": pnl,
                "target_reached": bool(current is not None and target is not None and current >= target),
                "reached_today": bool(daily.get("alcanzo_objetivo", False)),
                "daily_change_pct": daily_change,
                "day_min": day_min,
                "day_max": day_max,
                "daily_initial": initial,
                "queries_today": daily.get("consultas_steam", 0),
                "last_timestamp": timestamp,
                "next_refresh": ttl,
                "ttl_seconds": max(0, int(ttl - now)) if ttl else None,
                "from_cache": bool(cache.get("from_cache", False)),
                "cache_fresh": bool(ttl and ttl > now),
                "cache_error": cache.get("error"),
                "history_points": len(hist)
            })

        state = copy.deepcopy(estado_app)
        stats_snapshot = copy.deepcopy(stats)
        daily_stats_snapshot = copy.deepcopy(stats_diarias)
        alerts_snapshot = copy.deepcopy(notificados)
        fall_snapshot = copy.deepcopy(alertas_caida)
        history_snapshot = copy.deepcopy(historial_precios)
        daily_history_snapshot = copy.deepcopy(historial_diario)
        cycle = ciclo_numero
        reviewed = skins_revisadas_total
        last_scan = ultimo_escaneo or state.get("ultimo_escaneo")

    history = {}
    for skin_name, points in history_snapshot.items():
        valid = []
        for point in points if isinstance(points, list) else []:
            try:
                ts = float(point.get("timestamp"))
                price = float(point.get("precio"))
                if price > 0:
                    valid.append({"timestamp": ts, "price": price})
            except (AttributeError, TypeError, ValueError):
                continue
        history[skin_name] = valid[-250:]

    alert_items = []
    for skin_name, value in alerts_snapshot.items():
        if isinstance(value, dict):
            ts = value.get("timestamp") or value.get("time")
            alert_items.append({"skin": skin_name, "timestamp": ts, "tipo": "Notificación de objetivo"})
        else:
            alert_items.append({"skin": skin_name, "timestamp": None, "tipo": "Notificación de objetivo"})
    for skin_name, value in fall_snapshot.items():
        if isinstance(value, dict):
            ts = value.get("timestamp") or value.get("time")
            alert_items.append({"skin": skin_name, "timestamp": ts, "tipo": "Alerta de caída acelerada"})
    alert_items.sort(key=lambda x: x.get("timestamp") or 0, reverse=True)

    # `errores` is a general counter that often increments alongside a category counter.
    # Use the greater of the general total and the sum of categorized totals to avoid
    # presenting the same failure twice in the dashboard KPI.
    errores_generales = int(state.get("errores", 0) or 0)
    errores_por_categoria = sum(int(state.get(k, 0) or 0) for k in (
        "errores_429", "errores_timeout", "errores_http",
        "errores_telegram", "errores_github"
    ))
    total_errors = max(errores_generales, errores_por_categoria)
    pnl_values = [x["pnl"] for x in skins if x["pnl"] is not None]
    net_values = [x["net"] for x in skins if x["net"] is not None]
    return jsonify({
        "generated_at": datetime.now(ZONA_ARG).isoformat(),
        "bot_version": "dashboard-2",
        "estado_app": state,
        "ultimo_escaneo": last_scan,
        "ciclo_numero": cycle,
        "skins_revisadas_total": reviewed,
        "stats": stats_snapshot,
        "stats_diarias": daily_stats_snapshot,
        "historial_diario": daily_history_snapshot,
        "skins": skins,
        "history": history,
        "alertas": alert_items[:30],
        "kpis": {
            "skins": len(skins),
            "targets": sum(1 for x in skins if x["target_reached"]),
            "net": sum(net_values),
            "pnl": sum(pnl_values),
            "alerts": len(alerts_snapshot),
            "errors": total_errors
        }
    })

def registrar_historial_precio(skin_name, precio):
    """Registra precios reales de Steam y conserva hasta 48 h / 500 puntos."""
    if precio is None:
        return
    try:
        precio = float(precio)
    except (ValueError, TypeError):
        return
    if precio <= 0:
        return

    ahora = time.time()
    with lock:
        historial = historial_precios.setdefault(skin_name, [])
        if historial:
            ultimo = historial[-1]
            if (
                ultimo.get("precio") == precio
                and ahora - ultimo.get("timestamp", 0) < 30
            ):
                return

        historial.append({"timestamp": ahora, "precio": precio})
        limite = ahora - (48 * 60 * 60)
        historial = [
            dato for dato in historial
            if isinstance(dato, dict) and dato.get("timestamp", 0) >= limite
        ]
        historial_precios[skin_name] = historial[-500:]

def obtener_precio_historico(skin_name, horas):
    """
    Busca un precio cercano al período solicitado.

    No utiliza datos demasiado alejados del momento buscado.
    Esto evita calcular variaciones falsas si el bot estuvo
    apagado o sin datos durante varias horas.
    """

    with lock:
        historial = copy.deepcopy(historial_precios.get(skin_name, []))

    if not historial:
        return None

    ahora = time.time()

    objetivo = ahora - (horas * 60 * 60)

    # Tolerancia permitida según el período solicitado.
    if horas == 1:
        tolerancia = 15 * 60       # ±15 minutos

    elif horas == 3:
        tolerancia = 30 * 60       # ±30 minutos

    elif horas == 6:
        tolerancia = 60 * 60       # ±1 hora

    elif horas == 24:
        tolerancia = 4 * 60 * 60   # ±4 horas

    else:
        tolerancia = 60 * 60       # ±1 hora

    mejor = None
    mejor_distancia = None

    for dato in historial:

        timestamp = dato.get("timestamp")
        precio = dato.get("precio")

        if timestamp is None or precio is None:
            continue

        distancia = abs(
            timestamp - objetivo
        )

        # Ignorar datos demasiado alejados
        if distancia > tolerancia:
            continue

        if (
            mejor is None
            or distancia < mejor_distancia
        ):
            mejor = precio
            mejor_distancia = distancia

    return mejor

def calcular_variacion_porcentual(precio_actual, precio_anterior):
    if precio_actual is None or precio_anterior is None:
        return None

    if precio_anterior <= 0:
        return None

    return ((precio_actual - precio_anterior) / precio_anterior) * 100

def obtener_analisis_historial(skin_name, precio_actual=None):

    if precio_actual is None:

        info = obtener_precio_actual_comando(
            skin_name
        )

        if not info:
            return None

        precio_actual = info.get("precio")

    if precio_actual is None:
        return None

    precio_1h = obtener_precio_historico(skin_name, 1)
    precio_3h = obtener_precio_historico(skin_name, 3)
    precio_6h = obtener_precio_historico(skin_name, 6)
    precio_24h = obtener_precio_historico(skin_name, 24)

    return {
        "precio_actual": precio_actual,

        "precio_1h": precio_1h,
        "precio_3h": precio_3h,
        "precio_6h": precio_6h,
        "precio_24h": precio_24h,

        "variacion_1h": calcular_variacion_porcentual(
            precio_actual,
            precio_1h
        ),

        "variacion_3h": calcular_variacion_porcentual(
            precio_actual,
            precio_3h
        ),

        "variacion_6h": calcular_variacion_porcentual(
            precio_actual,
            precio_6h
        ),

        "variacion_24h": calcular_variacion_porcentual(
            precio_actual,
            precio_24h
        )
    }

def detectar_caida_acelerada(
    skin_name,
    precio_actual
):
    """
    Detecta caídas rápidas utilizando
    el historial real obtenido desde Steam.
    """

    analisis = obtener_analisis_historial(
        skin_name,
        precio_actual
    )

    if not analisis:
        return None

    variacion_1h = analisis["variacion_1h"]
    variacion_3h = analisis["variacion_3h"]
    variacion_6h = analisis["variacion_6h"]

    # Necesitamos como mínimo datos de 1h y 3h
    if (
        variacion_1h is None
        or variacion_3h is None
    ):
        return None

    # ==================================================
    # CONDICIÓN DE CAÍDA ACELERADA
    # ==================================================

    caida_1h = variacion_1h <= -1.5
    caida_3h = variacion_3h <= -3.0

    if not (
        caida_1h
        and caida_3h
    ):
        return None

    # ==================================================
    # COOLDOWN DE ALERTA
    # ==================================================

    ahora = time.time()

    with lock:
        ultima_alerta = alertas_caida.get(skin_name, 0)
        # No volver a avisar durante 6 horas
        if ahora - ultima_alerta < 6 * 60 * 60:
            return None
        alertas_caida[skin_name] = ahora

    return analisis

def buscar_precio(market_hash_name, session):
    ahora = time.time()

    # =========================
    # CACHE
    # =========================

    with lock:
        cache_data = price_cache.get(market_hash_name)

    if cache_data:

        next_refresh = cache_data.get("next_refresh", 0)

        # Cache todavía vigente
        if ahora < next_refresh:

            with lock:
                stats["cache_hits"] += 1
                stats_diarias["cache_hits"] += 1

            buy_price = cache_data.get("buy_price")

            return {
                "buy_price": buy_price,
                "name": cache_data.get(
                    "name",
                    market_hash_name
                ),
                "from_cache": True,
                "error": None
            }

    # =========================
    # RATE LIMIT GLOBAL
    # =========================

    if steam_rate_limit_activo():

        restante = max(
            1,
            int(GLOBAL_429_PAUSE_UNTIL - time.time())
        )

        print(
            f"[STEAM PAUSE] "
            f"No se consulta {market_hash_name} "
            f"por {restante}s"
        )

        return {
            "buy_price": None,
            "name": market_hash_name,
            "from_cache": False,
            "error": "global_429"
        }

    # =========================
    # STEAM ORDERBOOK
    # =========================
    # Este es el mismo método del bot principal.
    # No necesita ITEM_NAME_ID: consulta por nombre exacto de la skin.

    params = {
        "q": "Load",
        "qp": json.dumps(
            [730, market_hash_name],
            ensure_ascii=False,
            separators=(",", ":")
        )
    }

    try:

        # =========================
        # REQUEST
        # =========================

        inicio_request = time.time()

        with lock:
            stats["requests_steam"] += 1
            stats_diarias["requests_steam"] += 1

        r = session.get(
            "https://steamcommunity.com/market/orderbook",
            params=params,
            headers=get_headers(),
            timeout=(10, 25)
        )

        duracion_request = time.time() - inicio_request

        with lock:
            stats["tiempo_consultas"] += duracion_request

        # =========================
        # HTTP 429
        # =========================

        if r.status_code == 429:

            with lock:
                stats["requests_fallidas"] += 1
                stats_diarias["requests_fallidas"] += 1

            estado_app["errores"] += 1
            estado_app["errores_429"] += 1

            print(
                f"[STEAM 429 ORDERBOOK] "
                f"{market_hash_name} | Steam respondió 429"
            )

            registrar_429()

            return {
                "buy_price": None,
                "name": market_hash_name,
                "from_cache": False,
                "error": "429"
            }

        # =========================
        # OTROS ERRORES HTTP
        # =========================

        if r.status_code != 200:

            print(
                f"[HTTP ERROR ORDERBOOK] "
                f"{market_hash_name} | {r.status_code} | "
                f"{r.text[:250]}"
            )

            with lock:
                stats["requests_fallidas"] += 1
                stats_diarias["requests_fallidas"] += 1

            estado_app["errores"] += 1
            estado_app["errores_http"] += 1

            return {
                "buy_price": None,
                "name": market_hash_name,
                "from_cache": False,
                "error": "http_error"
            }

        # =========================
        # JSON ORDERBOOK
        # =========================

        try:
            response_data = r.json()
        except Exception as e:

            print(
                f"[ORDERBOOK JSON ERROR] "
                f"{market_hash_name}: {e} | {r.text[:250]}"
            )

            with lock:
                stats["requests_fallidas"] += 1
                stats_diarias["requests_fallidas"] += 1

            return {
                "buy_price": None,
                "name": market_hash_name,
                "from_cache": False,
                "error": "json_error"
            }

        outer = (
            response_data.get("data")
            if isinstance(response_data, dict)
            else None
        )

        if not isinstance(outer, dict) or outer.get("success") not in (True, 1):

            print(
                f"[ORDERBOOK] Steam no confirmó la consulta de "
                f"{market_hash_name}: {str(response_data)[:350]}"
            )

            with lock:
                stats["requests_fallidas"] += 1
                stats_diarias["requests_fallidas"] += 1

            return {
                "buy_price": None,
                "name": market_hash_name,
                "from_cache": False,
                "error": "steam_false"
            }

        book = outer.get("data")

        if not isinstance(book, dict):

            print(
                f"[ORDERBOOK] Falta la información del libro de órdenes "
                f"para {market_hash_name}: {str(response_data)[:350]}"
            )

            with lock:
                stats["requests_fallidas"] += 1
                stats_diarias["requests_fallidas"] += 1

            return {
                "buy_price": None,
                "name": market_hash_name,
                "from_cache": False,
                "error": "json_error"
            }

        # La moneda se fija en USD mediante la cookie steamCurrencyId=1.
        # Validamos eCurrency para no guardar por error un precio en otra moneda.
        try:
            currency = int(book.get("eCurrency"))
        except (TypeError, ValueError):
            currency = None

        print(
            f"[ORDERBOOK DIAG] {market_hash_name} | "
            f"eCurrency={currency}"
        )

        if currency != 1:

            print(
                f"[ORDERBOOK MONEDA] {market_hash_name} | "
                f"Se esperaba USD (1), Steam devolvió {currency}. "
                f"No se guarda este precio."
            )

            with lock:
                stats["requests_fallidas"] += 1
                stats_diarias["requests_fallidas"] += 1

            return {
                "buy_price": None,
                "name": market_hash_name,
                "from_cache": False,
                "error": "currency_not_usd"
            }

        # amtMaxBuyOrder es el importe de la mejor orden de compra,
        # expresado en centavos. Lo convertimos a dólares.
        buy_price_raw = book.get("amtMaxBuyOrder")

        try:
            buy_cents = int(buy_price_raw) if buy_price_raw is not None else 0
            buy_price = buy_cents / 100.0 if buy_cents > 0 else None
        except (TypeError, ValueError, OverflowError):
            buy_price = None

        registrar_exito_steam()

        with lock:
            stats["requests_exitosas"] += 1
            stats_diarias["requests_exitosas"] += 1

        if buy_price is None or buy_price <= 0:

            print(
                f"[ORDERBOOK] No hay Buy Order válida para "
                f"{market_hash_name} | amtMaxBuyOrder={buy_price_raw}"
            )

            return {
                "buy_price": None,
                "name": market_hash_name,
                "from_cache": False,
                "error": "no_buy_price"
            }

        # =========================
        # CALCULAR TTL
        # =========================

        datos_venta = obtener_datos_venta(market_hash_name)

        if datos_venta:
            precio_objetivo = datos_venta["precio_objetivo"]
        else:
            precio_objetivo = 0

        ttl = calcular_ttl(
            buy_price,
            precio_objetivo
        )

        next_refresh = (
            time.time() + ttl
        )

        # =========================
        # CACHE
        # =========================

        with lock:

            price_cache[
                market_hash_name
            ] = {
                "buy_price": buy_price,
                "name": market_hash_name,
                "timestamp": time.time(),
                "next_refresh": next_refresh
            }



        # Registrar únicamente el precio real obtenido desde Steam
        registrar_historial_precio(
            market_hash_name,
            buy_price
        )

        return {
            "buy_price": buy_price,
            "name": market_hash_name,
            "from_cache": False,
            "error": None
        }

    # =========================
    # TIMEOUT
    # =========================

    except requests.exceptions.Timeout as e:

        print(
            f"[TIMEOUT] "
            f"{market_hash_name}: {e}"
        )

        with lock:

            stats["requests_fallidas"] += 1
            stats_diarias["requests_fallidas"] += 1

        estado_app["errores"] += 1
        estado_app["errores_timeout"] += 1

        return {
            "buy_price": None,
            "name": market_hash_name,
            "from_cache": False,
            "error": "timeout"
        }

    # =========================
    # OTROS ERRORES
    # =========================

    except Exception as e:

        print(
            f"[ERROR HISTOGRAM] "
            f"{market_hash_name} | "
            f"{type(e).__name__}: {e}"
        )

        with lock:

            stats["requests_fallidas"] += 1
            stats_diarias["requests_fallidas"] += 1

        return {
            "buy_price": None,
            "name": market_hash_name,
            "from_cache": False,
            "error": "exception"
        }

def registrar_precio_diario(
    skin_name,
    precio_actual,
    precio_objetivo,
    from_cache
):
    global historial_diario

    if precio_actual is None:
        return

    with lock:

        datos = historial_diario.setdefault(
            skin_name,
            {
                "inicial": None,
                "actual": None,
                "minimo": None,
                "maximo": None,
                "consultas_steam": 0,
                "alcanzo_objetivo": False
            }
        )

        # Primer precio observado del día
        if datos["inicial"] is None:
            datos["inicial"] = precio_actual
            datos["minimo"] = precio_actual
            datos["maximo"] = precio_actual

        # Actualizar precio actual
        datos["actual"] = precio_actual

        # Mínimo y máximo del día
        if precio_actual < datos["minimo"]:
            datos["minimo"] = precio_actual

        if precio_actual > datos["maximo"]:
            datos["maximo"] = precio_actual

        # Solo contamos consultas reales a Steam
        if not from_cache:
            datos["consultas_steam"] += 1

        # ¿Alcanzó el objetivo?
        if precio_actual >= precio_objetivo:
            datos["alcanzo_objetivo"] = True

def enviar_telegram_largo(mensaje, max_caracteres=3800):
    """
    Envía mensajes largos de Telegram divididos en varias partes.
    """

    if not mensaje:
        return

    bloques = mensaje.split("\n\n")
    partes = []
    actual = ""

    for bloque in bloques:

        bloque = bloque.strip()

        if not bloque:
            continue

        candidato = (
            f"{actual}\n\n{bloque}"
            if actual
            else bloque
        )

        if len(candidato) <= max_caracteres:

            actual = candidato

        else:

            if actual:
                partes.append(actual)

            if len(bloque) <= max_caracteres:

                actual = bloque

            else:

                for i in range(0, len(bloque), max_caracteres):
                    partes.append(
                        bloque[i:i + max_caracteres]
                    )

                actual = ""

    if actual:
        partes.append(actual)

    for parte in partes:

        enviar_telegram(parte)

        time.sleep(0.5)


def formatear_tiempo_desde(timestamp):
    """
    Convierte un timestamp en algo legible:
    hace 20 segundos
    hace 5 minutos
    hace 2 horas
    etc.
    """

    if not timestamp:
        return "sin datos"

    try:

        segundos = max(
            0,
            time.time() - float(timestamp)
        )

    except Exception:

        return "sin datos"

    if segundos < 60:

        return f"hace {int(segundos)} segundos"

    minutos = segundos / 60

    if minutos < 60:

        return f"hace {int(minutos)} minutos"

    horas = minutos / 60

    if horas < 24:

        return f"hace {int(horas)} horas"

    dias = horas / 24

    return f"hace {int(dias)} días"


def obtener_precio_actual_comando(skin_name):
    """
    Obtiene el mejor dato disponible para los comandos de Telegram.

    Prioridad:
    1. Cache vigente
    2. Última observación real de Steam

    IMPORTANTE:
    Nunca presenta un cache vencido como precio actual.
    """

    ahora = time.time()

    with lock:
        cache = price_cache.get(skin_name)

    # ==========================================================
    # CACHE
    # ==========================================================

    if cache:
        precio = cache.get("buy_price")
        timestamp = cache.get("timestamp", 0)
        next_refresh = cache.get("next_refresh", 0)

        if precio is not None:

            # Cache todavía vigente
            if ahora < next_refresh:

                return {
                    "precio": precio,
                    "fuente": "cache",
                    "timestamp": timestamp,
                    "actual": True,
                    "cache_vigente": True,
                    "segundos_antiguedad": max(
                        0,
                        ahora - timestamp
                    ),
                    "segundos_para_refresh": max(
                        0,
                        next_refresh - ahora
                    )
                }

            # Cache vencido:
            # NO lo presentamos como actual.
            cache_vencido = {
                "precio": precio,
                "fuente": "cache_expirado",
                "timestamp": timestamp,
                "actual": False,
                "cache_vigente": False,
                "segundos_antiguedad": max(
                    0,
                    ahora - timestamp
                ),
                "segundos_para_refresh": 0
            }

        else:
            cache_vencido = None

    else:
        cache_vencido = None

    # ==========================================================
    # ÚLTIMA OBSERVACIÓN REAL DE STEAM
    # ==========================================================

    historial = historial_precios.get(
        skin_name,
        []
    )

    if historial:

        observacion = historial[-1]

        if isinstance(observacion, dict):

            precio = observacion.get("precio")

            if precio is None:
                precio = observacion.get("buy_price")

            timestamp = observacion.get(
                "timestamp"
            )

            if precio is not None:

                antiguedad = (
                    ahora - timestamp
                    if timestamp
                    else None
                )

                return {
                    "precio": precio,
                    "fuente": "steam",
                    "timestamp": timestamp,
                    "actual": False,
                    "cache_vigente": False,
                    "segundos_antiguedad": max(
                        0,
                        antiguedad
                    ) if antiguedad is not None else None,
                    "segundos_para_refresh": 0
                }

    # ==========================================================
    # NO HAY HISTORIAL
    # ==========================================================

    if cache_vencido:
        return cache_vencido

    return None

def comando_estado():

    ahora = time.time()

    # ==========================================
    # ESTADÍSTICAS DEL CICLO ACTUAL
    # ==========================================

    with lock:

        ciclo_actual = ciclo_numero
        skins_ciclo = skins_revisadas_total

        requests_ciclo = stats.get(
            "requests_steam",
            0
        )

        exitosas_ciclo = stats.get(
            "requests_exitosas",
            0
        )

        fallidas_ciclo = stats.get(
            "requests_fallidas",
            0
        )

        cache_ciclo = stats.get(
            "cache_hits",
            0
        )

        alertas_ciclo = stats.get(
            "alertas_enviadas",
            0
        )

        tiempo_consultas = stats.get(
            "tiempo_consultas",
            0.0
        )

        # ======================================
        # ESTADÍSTICAS DEL DÍA
        # ======================================

        ciclos_dia = stats_diarias.get(
            "ciclos",
            0
        )

        skins_dia = stats_diarias.get(
            "skins_revisadas",
            0
        )

        requests_dia = stats_diarias.get(
            "requests_steam",
            0
        )

        exitosas_dia = stats_diarias.get(
            "requests_exitosas",
            0
        )

        fallidas_dia = stats_diarias.get(
            "requests_fallidas",
            0
        )

        cache_dia = stats_diarias.get(
            "cache_hits",
            0
        )

        alertas_dia = stats_diarias.get(
            "alertas_enviadas",
            0
        )

        pausas_dia = stats_diarias.get(
            "pausas_programadas",
            0
        )

        ultimo_escaneo = estado_app.get(
            "ultimo_escaneo"
        )

    # ==========================================
    # TIEMPO PROMEDIO
    # ==========================================

    if requests_ciclo > 0:

        promedio = (
            tiempo_consultas
            / requests_ciclo
        )

        promedio_texto = (
            f"{promedio:.2f}s"
        )

    else:

        promedio_texto = "sin datos"


    # ==========================================
    # PAUSA GLOBAL 429
    # ==========================================

    if GLOBAL_429_PAUSE_UNTIL > ahora:

        restante_429 = int(
            GLOBAL_429_PAUSE_UNTIL - ahora
        )

        estado_429 = (
            f"🚨 ACTIVA "
            f"({restante_429}s restantes)"
        )

    else:

        estado_429 = "🟢 No activa"

    # ==========================================
    # MENSAJE
    # ==========================================

    mensaje = (
        "🤖 ESTADO DEL BOT\n\n"

        f"🟢 Bot activo: "
        f"{'Sí' if estado_app['activo'] else 'No'}\n"

        f"🔄 Ciclo actual: "
        f"{ciclo_actual}\n"

        f"🔎 Skins revisadas ciclo: "
        f"{skins_ciclo}/{len(skins_a_vigilar)}\n"

        f"📊 Ciclos hoy: "
        f"{ciclos_dia}\n"

        f"📅 Skins revisadas hoy: "
        f"{skins_dia}\n"

        f"🕒 Último escaneo: "
        f"{formatear_tiempo_desde(ultimo_escaneo)}\n"

        f"⚠️ Errores: "
        f"{estado_app.get('errores', 0)}\n\n"

        "📡 STEAM — CICLO ACTUAL\n"

        f"Requests: "
        f"{requests_ciclo}\n"

        f"Exitosas: "
        f"{exitosas_ciclo}\n"

        f"Fallidas: "
        f"{fallidas_ciclo}\n"

        f"Cache hits: "
        f"{cache_ciclo}\n"

        f"Alertas: "
        f"{alertas_ciclo}\n"

        f"Promedio request: "
        f"{promedio_texto}\n\n"

        "📊 STEAM — HOY\n"

        f"Requests: "
        f"{requests_dia}\n"

        f"Exitosas: "
        f"{exitosas_dia}\n"

        f"Fallidas: "
        f"{fallidas_dia}\n"

        f"Cache hits: "
        f"{cache_dia}\n"

        f"Alertas: "
        f"{alertas_dia}\n"

        f"Pausas programadas: "
        f"{pausas_dia}\n\n"


        "🚨 STEAM 429\n"

        f"{estado_429}\n\n"

        f"💾 Cache actual: "
        f"{len(price_cache)} skins"
    )

    return mensaje

def comando_precios():

    mensaje = "💰 PRECIOS ACTUALES\n\n"

    encontrados = 0

    for skin_name, datos in skins_a_vigilar.items():

        info = obtener_precio_actual_comando(
            skin_name
        )

        if not info:

            mensaje += (
                f"🔹 {skin_name}\n"
                "   ❓ Sin precio disponible\n\n"
            )

            continue

        encontrados += 1

        precio = info["precio"]
        fuente = info["fuente"]

        actual = info.get(
            "actual",
            False
        )

        antiguedad = info.get(
            "segundos_antiguedad"
        )

        if actual:
            estado_dato = "🟢 ACTUAL"
        elif fuente == "cache_expirado":
            estado_dato = "🟠 CACHE VENCIDO"
        else:
            estado_dato = "🟡 ÚLTIMA OBSERVACIÓN"

        venta = obtener_datos_venta(
            skin_name
        )

        if venta:

            neto = calcular_neto_venta(
                precio
            )

            diferencia = neto - venta["pagado"]

            if diferencia >= 0:

                resultado = (
                    f"🟢 +${diferencia:.2f}"
                )

            else:

                resultado = (
                    f"🔻 -${abs(diferencia):.2f}"
                )

            objetivo = venta["precio_objetivo"]

            if precio >= objetivo:

                estado_objetivo = "🎯 OBJETIVO"

            else:

                faltante = (
                    (objetivo - precio)
                    / objetivo
                    * 100
                )

                estado_objetivo = (
                    f"📉 Falta {faltante:.1f}%"
                )

            mensaje += (
                f"🔹 {skin_name}\n"
                f"   💵 Buy Order: ${precio:.2f}\n"
                f"   💰 Neto venta: ${neto:.2f}\n"
                f"   🧾 Pagaste: ${venta['pagado']:.2f}\n"
                f"   {resultado}\n"
                f"   {estado_objetivo}\n"
                f"   📡 {estado_dato}\n"
                f"   🕒 {formatear_tiempo_desde(info['timestamp'])}\n\n"
            )

        else:

            mensaje += (
                f"🔹 {skin_name}\n"
                f"   💵 Buy Order: ${precio:.2f}\n\n"
            )

    if encontrados == 0:

        mensaje += (
            "❌ No hay precios actuales "
            "disponibles todavía."
        )

    return mensaje


def comando_objetivos():

    candidatos = []

    for skin_name in skins_a_vigilar:

        venta = obtener_datos_venta(
            skin_name
        )

        if not venta:
            continue

        info = obtener_precio_actual_comando(
            skin_name
        )

        if not info:
            continue

        if not info.get("actual", False):
            continue

        precio = info["precio"]
        objetivo = venta["precio_objetivo"]

        if objetivo <= 0:
            continue

        distancia = (
            (objetivo - precio)
            / objetivo
            * 100
        )

        if distancia <= 20:

            candidatos.append(
                (
                    distancia,
                    skin_name,
                    precio,
                    objetivo
                )
            )

    candidatos.sort(
        key=lambda x: x[0]
    )

    if not candidatos:

        return (
            "🎯 OBJETIVOS\n\n"
            "No hay skins dentro del "
            "20% del precio objetivo."
        )

    mensaje = (
        "🎯 SKINS CERCA DEL OBJETIVO\n\n"
    )

    for distancia, skin_name, precio, objetivo in candidatos:

        if distancia <= 0:

            estado = "🟢 OBJETIVO ALCANZADO"

        else:

            estado = (
                f"📉 Falta {distancia:.1f}%"
            )

        mensaje += (
            f"🔹 {skin_name}\n"
            f"   💵 Actual: ${precio:.2f}\n"
            f"   🎯 Objetivo: ${objetivo:.2f}\n"
            f"   {estado}\n\n"
        )

    return mensaje


def comando_alertas():

    ahora = time.time()
    limite = ahora - 86400

    recientes = []

    for skin_name, timestamp in alertas_caida.items():

        try:

            timestamp = float(timestamp)

        except Exception:

            continue

        if timestamp >= limite:

            recientes.append(
                (
                    timestamp,
                    skin_name
                )
            )

    recientes.sort(
        reverse=True
    )

    if not recientes:

        return (
            "🚨 ALERTAS DE CAÍDA\n\n"
            "No hubo alertas de caída "
            "en las últimas 24 horas."
        )

    mensaje = (
        "🚨 ALERTAS DE CAÍDA — ÚLTIMAS 24H\n\n"
    )

    for timestamp, skin_name in recientes:

        analisis = obtener_analisis_historial(
            skin_name
        )

        mensaje += (
            f"🔻 {skin_name}\n"
            f"   🕒 {formatear_tiempo_desde(timestamp)}\n"
        )

        if analisis:

            v1 = analisis.get(
                "variacion_1h"
            )

            v3 = analisis.get(
                "variacion_3h"
            )

            v6 = analisis.get(
                "variacion_6h"
            )

            if v1 is not None:

                mensaje += (
                    f"   📉 1h: {v1:+.1f}%\n"
                )

            if v3 is not None:

                mensaje += (
                    f"   📉 3h: {v3:+.1f}%\n"
                )

            if v6 is not None:

                mensaje += (
                    f"   📉 6h: {v6:+.1f}%\n"
                )

        mensaje += "\n"

    return mensaje


def comando_top():

    datos = []

    for skin_name, info in historial_diario.items():

        inicial = info.get("inicial")
        actual = info.get("actual")

        if inicial is None or actual is None:
            continue

        try:

            inicial = float(inicial)
            actual = float(actual)

        except Exception:

            continue

        if inicial <= 0:
            continue

        variacion = (
            (actual - inicial)
            / inicial
            * 100
        )

        datos.append(
            (
                variacion,
                skin_name,
                inicial,
                actual
            )
        )

    if not datos:

        return (
            "📈 TOP DEL DÍA\n\n"
            "Todavía no hay suficientes "
            "datos diarios."
        )

    subidas = sorted(
        datos,
        key=lambda x: x[0],
        reverse=True
    )[:5]

    bajadas = sorted(
        datos,
        key=lambda x: x[0]
    )[:5]

    mensaje = "📈 TOP DEL DÍA\n\n"

    mensaje += "🟢 MAYORES SUBIDAS\n\n"

    for variacion, skin_name, inicial, actual in subidas:

        mensaje += (
            f"🔹 {skin_name}\n"
            f"   ${inicial:.2f} → ${actual:.2f}\n"
            f"   📈 {variacion:+.1f}%\n\n"
        )

    mensaje += "🔻 MAYORES BAJADAS\n\n"

    for variacion, skin_name, inicial, actual in bajadas:

        mensaje += (
            f"🔹 {skin_name}\n"
            f"   ${inicial:.2f} → ${actual:.2f}\n"
            f"   📉 {variacion:+.1f}%\n\n"
        )

    return mensaje


def buscar_skin_por_texto(texto):

    texto = texto.strip()

    if not texto:
        return None

    texto_normalizado = normalizar(
        texto
    )

    # Coincidencia exacta
    for skin_name in skins_a_vigilar:

        if normalizar(skin_name) == texto_normalizado:

            return skin_name

    # Coincidencia parcial
    coincidencias = []

    for skin_name in skins_a_vigilar:

        if texto_normalizado in normalizar(
            skin_name
        ):

            coincidencias.append(
                skin_name
            )

    if len(coincidencias) == 1:

        return coincidencias[0]

    return None


def comando_historial(argumento):

    if not argumento.strip():

        return (
            "📊 HISTORIAL\n\n"
            "Uso:\n"
            "/historial Nombre de la skin\n\n"
            "Ejemplo:\n"
            "/historial M4A4 | Asiimov (Well-Worn)"
        )

    skin_name = buscar_skin_por_texto(
        argumento
    )

    if not skin_name:

        return (
            "❌ No encontré una única skin "
            "con ese nombre.\n\n"
            "Probá usando el nombre completo."
        )

    analisis = obtener_analisis_historial(
        skin_name
    )

    if not analisis:

        return (
            f"📊 {skin_name}\n\n"
            "Todavía no hay suficiente "
            "historial registrado."
        )

    info_actual = obtener_precio_actual_comando(
        skin_name
    )

    mensaje = (
        f"📊 HISTORIAL\n\n"
        f"🔹 {skin_name}\n\n"
    )

    if info_actual:

        mensaje += (
            f"💵 Actual: ${info_actual['precio']:.2f}\n"
        )

    periodos = [
        ("1h", "precio_1h", "variacion_1h"),
        ("3h", "precio_3h", "variacion_3h"),
        ("6h", "precio_6h", "variacion_6h"),
        ("24h", "precio_24h", "variacion_24h"),
    ]

    for nombre, clave_precio, clave_variacion in periodos:

        precio = analisis.get(
            clave_precio
        )

        variacion = analisis.get(
            clave_variacion
        )

        if precio is None:

            mensaje += (
                f"📉 {nombre}: sin datos\n"
            )

        elif variacion is None:

            mensaje += (
                f"📉 {nombre}: ${precio:.2f}\n"
            )

        else:

            mensaje += (
                f"📉 {nombre}: "
                f"${precio:.2f} "
                f"({variacion:+.1f}%)\n"
            )

    venta = obtener_datos_venta(
        skin_name
    )

    if venta and info_actual:

        precio = info_actual["precio"]

        neto = calcular_neto_venta(
            precio
        )

        diferencia = (
            neto - venta["pagado"]
        )

        mensaje += (
            "\n💰 DATOS DE VENTA\n"
            f"Pagaste: ${venta['pagado']:.2f}\n"
            f"Neto actual: ${neto:.2f}\n"
        )

        if diferencia >= 0:

            mensaje += (
                f"🟢 Ganancia: ${diferencia:.2f}\n"
            )

        else:

            mensaje += (
                f"🔻 Pérdida: ${abs(diferencia):.2f}\n"
            )

        mensaje += (
            f"🎯 Objetivo: "
            f"${venta['precio_objetivo']:.2f}\n"
        )

    return mensaje


def procesar_comando_telegram(texto):

    texto = texto.strip()

    if not texto:

        return None

    partes = texto.split(
        maxsplit=1
    )

    comando = partes[0].lower()

    argumento = (
        partes[1].strip()
        if len(partes) > 1
        else ""
    )

    # Permite /estado@NombreDelBot
    if "@" in comando:

        comando = comando.split(
            "@",
            1
        )[0]

    if comando in (
        "/ayuda",
        "/start"
    ):

        return (
            "🤖 COMANDOS DISPONIBLES\n\n"
            "/resumen — resumen del día hasta ahora\n"
            "/estado — estado general del bot\n"
            "/precios — precios actuales\n"
            "/objetivos — skins cerca del objetivo\n"
            "/alertas — alertas de caída recientes\n"
            "/top — mayores subidas y bajadas del día\n"
            "/historial Nombre — historial de una skin\n"
            "/ayuda — mostrar esta ayuda"
        )

    if comando == "/resumen":

        return "RESUMEN_DIARIO"

    if comando == "/estado":

        return comando_estado()

    if comando == "/precios":

        return comando_precios()

    if comando == "/objetivos":

        return comando_objetivos()

    if comando == "/alertas":

        return comando_alertas()

    if comando == "/top":

        return comando_top()

    if comando == "/historial":

        return comando_historial(
            argumento
        )

    return (
        "❓ Comando desconocido.\n\n"
        "Usá /ayuda para ver los comandos disponibles."
    )

def enviar_resumen_diario(manual=False):
    global historial_diario

    fecha = datetime.now(ZONA_ARG).strftime("%d/%m/%Y")

    subieron = 0
    bajaron = 0
    sin_cambios = 0
    alcanzaron_objetivo = 0
    cerca_objetivo = 0

    mayor_subida = None
    mayor_bajada = None

    detalles = []

    with lock:
        datos_copia = {
            skin: datos.copy()
            for skin, datos in historial_diario.items()
        }

    for skin_name in skins_a_vigilar:

        datos_venta = obtener_datos_venta(skin_name)

        if not datos_venta:
            continue

        precio_objetivo = datos_venta["precio_objetivo"]

        datos = datos_copia.get(skin_name, {})

        inicial = datos.get("inicial")
        actual = datos.get("actual")
        minimo = datos.get("minimo")
        maximo = datos.get("maximo")
        consultas = datos.get("consultas_steam", 0)
        alcanzo = datos.get("alcanzo_objetivo", False)

        if inicial is None or actual is None:
            detalles.append(
                f"⚪ {skin_name}\n"
                f"   Sin datos suficientes hoy."
            )
            continue

        variacion = actual - inicial

        if inicial > 0:
            variacion_pct = (
                variacion / inicial
            ) * 100
        else:
            variacion_pct = 0

        # Clasificación
        if variacion > 0.009:
            emoji = "📈"
            subieron += 1

        elif variacion < -0.009:
            emoji = "📉"
            bajaron += 1

        else:
            emoji = "➡️"
            sin_cambios += 1

        if alcanzo:
            alcanzaron_objetivo += 1

        distancia_objetivo = (
            (precio_objetivo - actual)
            / precio_objetivo
        ) * 100

        if 0 <= distancia_objetivo <= 5:
            cerca_objetivo += 1

        # Mayor subida
        if mayor_subida is None or variacion_pct > mayor_subida[1]:
            mayor_subida = (
                skin_name,
                variacion_pct
            )

        # Mayor bajada
        if mayor_bajada is None or variacion_pct < mayor_bajada[1]:
            mayor_bajada = (
                skin_name,
                variacion_pct
            )

        if distancia_objetivo > 0:
            objetivo_texto = (
                f"Faltan ${precio_objetivo - actual:.2f} "
                f"({distancia_objetivo:.1f}%)"
            )
        else:
            objetivo_texto = "🎯 OBJETIVO ALCANZADO"

        datos_venta = obtener_datos_venta(skin_name)

        pagado = datos_venta["pagado"]
        perdida_maxima = datos_venta["perdida_maxima"]

        neto_actual = calcular_neto_venta(actual)
        resultado_actual = neto_actual - pagado

        if resultado_actual >= 0:
            resultado_texto = (
                f"🟢 Ganancia: ${resultado_actual:.2f}"
            )
        else:
            resultado_texto = (
                f"🔻 Pérdida: ${abs(resultado_actual):.2f}"
            )

        detalles.append(
            f"{emoji} {skin_name}\n"
            f"   💵 Buy Order: ${actual:.2f}\n"
            f"   💳 Neto venta: ${neto_actual:.2f}\n"
            f"   💰 Pagaste: ${pagado:.2f}\n"
            f"   {resultado_texto}\n"
            f"   🎯 Pérdida máxima: ${perdida_maxima:.2f}\n"
            f"   🎯 Objetivo: ${precio_objetivo:.2f}\n"
            f"   📊 Día: "
            f"{variacion:+.2f} "
            f"({variacion_pct:+.1f}%)\n"
            f"   ↕️ Min/Max: "
            f"${minimo:.2f} / ${maximo:.2f}\n"
            f"   🎯 {objetivo_texto}\n"
            f"   🔎 Steam: {consultas} consultas"
        )

    if manual:
        titulo_resumen = "📊 RESUMEN HASTA AHORA"
    else:
        titulo_resumen = "📊 RESUMEN DIARIO"

    mensaje = (
        f"{titulo_resumen}\n"
        f"📅 {fecha}\n\n"

        f"📈 Subieron: {subieron}\n"
        f"📉 Bajaron: {bajaron}\n"
        f"➡️ Sin cambios: {sin_cambios}\n"
        f"🎯 Alcanzaron objetivo: {alcanzaron_objetivo}\n"
        f"🔥 A menos de 5% del objetivo: {cerca_objetivo}\n\n"
    )

    if mayor_subida:
        mensaje += (
            f"🚀 Mayor subida:\n"
            f"{mayor_subida[0]} "
            f"({mayor_subida[1]:+.1f}%)\n\n"
        )

    if mayor_bajada:
        mensaje += (
            f"🔻 Mayor bajada:\n"
            f"{mayor_bajada[0]} "
            f"({mayor_bajada[1]:+.1f}%)\n\n"
        )

    mensaje += (
        "━━━━━━━━━━━━━━━━━━\n"
        "📋 DETALLE DE SKINS\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
    )

    mensaje += "\n\n".join(detalles)

    enviar_telegram(mensaje)
        
def enviar_telegram(mensaje):
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        data = {"chat_id": TELEGRAM_CHAT_ID, "text": mensaje}
        response = requests.post(url, data=data, timeout=15)

        if response.status_code == 200:
            print("[INFO] Mensaje enviado a Telegram exitosamente")
            return True
        else:
            print(
                f"[ERROR] Error al enviar mensaje a Telegram: {response.status_code}"
            )
            estado_app["errores"] += 1
            estado_app["errores_telegram"] += 1
            return False

    except Exception as e:
        print(f"[ERROR] No se pudo enviar el mensaje a Telegram: {e}")
        estado_app["errores"] += 1
        estado_app["errores_telegram"] += 1
        return False

# ==========================================================
# COMANDOS DE TELEGRAM
# ==========================================================

def escuchar_telegram():
    """
    Escucha comandos enviados al bot desde Telegram.
    """

    print("[TELEGRAM] Escuchador de comandos iniciado")

    offset = None
    ultimo_resumen_manual = 0
    errores_409 = 0

    # No se descartan actualizaciones pendientes al arrancar: así los comandos
    # enviados mientras el servicio estaba reiniciándose no se pierden.

    while estado_app["activo"]:

        try:

            url = (
                f"https://api.telegram.org/"
                f"bot{TELEGRAM_BOT_TOKEN}/getUpdates"
            )

            params = {
                "timeout": 25
            }

            if offset is not None:
                params["offset"] = offset

            response = requests.get(
                url,
                params=params,
                timeout=35
            )

            if response.status_code != 200:

                print(
                    f"[TELEGRAM] Error getUpdates: "
                    f"{response.status_code}"
                )

                # Telegram 409 suele indicar otra instancia con el MISMO token.
                # Esperar reduce ruido, pero no resuelve una instancia duplicada.
                if response.status_code == 409:
                    errores_409 += 1
                    espera = min(30 * errores_409, 180)
                    print(
                        "[TELEGRAM] ERROR 409: otra instancia puede estar usando "
                        f"getUpdates con este token. Reintento en {espera}s. "
                        "Verificá que no haya otro servicio/deploy usando el mismo token."
                    )
                    with lock:
                        estado_app["errores_telegram"] = estado_app.get("errores_telegram", 0) + 1
                    time.sleep(espera)
                else:
                    with lock:
                        estado_app["errores_telegram"] = estado_app.get("errores_telegram", 0) + 1
                    time.sleep(5)
                continue

            errores_409 = 0
            data = response.json()

            if not data.get("ok"):

                time.sleep(5)

                continue

            updates = data.get("result", [])

            for update in updates:

                offset = update["update_id"] + 1

                mensaje = update.get("message")

                if not mensaje:
                    continue

                chat = mensaje.get("chat", {})

                chat_id = str(
                    chat.get("id")
                )

                texto = mensaje.get(
                    "text",
                    ""
                ).strip()

                # ==========================================
                # SEGURIDAD
                # ==========================================

                if chat_id != str(TELEGRAM_CHAT_ID):

                    print(
                        f"[TELEGRAM] Comando ignorado "
                        f"desde chat no autorizado: {chat_id}"
                    )

                    continue

                # ==========================================
                # PROCESAR COMANDO
                # ==========================================

                resultado = procesar_comando_telegram(
                    texto
                )

                if resultado is None:
                    continue

                # ==========================================
                # /RESUMEN
                # ==========================================

                if resultado == "RESUMEN_DIARIO":

                    ahora = time.time()

                    if ahora - ultimo_resumen_manual < 30:

                        print(
                            "[TELEGRAM] /resumen ignorado: "
                            "cooldown activo"
                        )

                        continue

                    ultimo_resumen_manual = ahora

                    print(
                        "[TELEGRAM] Comando /resumen recibido"
                    )

                    enviar_resumen_diario(
                        manual=True
                    )

                    continue

                # ==========================================
                # OTROS COMANDOS
                # ==========================================

                print(
                    f"[TELEGRAM] Comando recibido: "
                    f"{texto}"
                )

                enviar_telegram_largo(
                    resultado
                )

        except requests.exceptions.Timeout:

            # Timeout normal por long polling.
            continue

        except Exception as e:

            print(
                f"[TELEGRAM] Error escuchando comandos: "
                f"{type(e).__name__}: {e}"
            )

            time.sleep(5)
def dividir_skins_en_grupos():

    lista = list(skins_a_vigilar.items())

    num_workers = 1

    grupos = [[] for _ in range(num_workers)]

    for i, item in enumerate(lista):

        grupos[i % num_workers].append(item)

    return grupos

def _worker_ejecucion(grupo_skins, worker_id):
    print(f"[DEBUG] Worker {worker_id} arrancó")

    global skins_revisadas_total
    global ciclo_numero
    global ultima_fecha_resumen
    global historial_diario
    global fecha_stats

    while estado_app["activo"]:

        # ==========================================
        # CAMBIO DE DÍA
        # ==========================================

        fecha_actual = (
            datetime.now(ZONA_ARG)
            .date()
            .isoformat()
        )

        if fecha_actual != ultima_fecha_resumen:

            print(
                "[RESUMEN DIARIO] "
                "Nuevo día detectado. "
                "Enviando resumen..."
            )

            enviar_resumen_diario()

            with lock:
                historial_diario = {
                    skin: {
                        "inicial": None,
                        "actual": None,
                        "minimo": None,
                        "maximo": None,
                        "consultas_steam": 0,
                        "alcanzo_objetivo": False
                    }
                    for skin in skins_a_vigilar
                }

                # ==========================================
                # RESETEAR ESTADÍSTICAS DEL NUEVO DÍA
                # ==========================================

                stats_diarias["ciclos"] = 0
                stats_diarias["skins_revisadas"] = 0
                stats_diarias["requests_steam"] = 0
                stats_diarias["requests_exitosas"] = 0
                stats_diarias["requests_fallidas"] = 0
                stats_diarias["cache_hits"] = 0
                stats_diarias["alertas_enviadas"] = 0
                stats_diarias["pausas_programadas"] = 0

            ultima_fecha_resumen = fecha_actual
            fecha_stats = fecha_actual

            # Guardar inmediatamente el nuevo estado del día
            guardar_estado()

        inicio_ciclo = time.time()

        # ==========================================
        # ORDENAR POR PRÓXIMA ACTUALIZACIÓN
        # ==========================================

        grupo_ordenado = sorted(
            grupo_skins,
            key=lambda item: price_cache.get(
                item[0],
                {}
            ).get("next_refresh", 0)
        )

        for skin_name, datos_skin in grupo_ordenado:

            datos_venta = obtener_datos_venta(skin_name)

            if not datos_venta:
                print(
                    f"[ERROR] No hay datos de venta para {skin_name}"
                )
                continue

            precio_objetivo = datos_venta["precio_objetivo"]

            # ==========================================
            # PAUSA GLOBAL STEAM
            # ==========================================

            if steam_rate_limit_activo():

                restante = max(
                    1,
                    int(
                        GLOBAL_429_PAUSE_UNTIL
                        - time.time()
                    )
                )

                print(
                    f"[STEAM PAUSE] "
                    f"Esperando {restante}s antes "
                    f"de continuar"
                )

                time.sleep(
                    min(restante, 60)
                )

                continue

            # ==========================================
            # SESSION
            # ==========================================

            session = SESSION

            # ==========================================
            # CONSULTA
            # ==========================================

            resultado = None

            MAX_INTENTOS = 2

            for intento in range(MAX_INTENTOS):

                resultado = buscar_precio(
                    skin_name,
                    session
                )

                # ------------------------------------------
                # RESULTADO VÁLIDO
                # ------------------------------------------

                if (
                    resultado is not None
                    and resultado.get("buy_price") is not None
                ):
                    break

                # ------------------------------------------
                # 429
                # ------------------------------------------

                if (
                    resultado is not None
                    and resultado.get("error") == "429"
                ):

                    print(
                        f"[RETRY] "
                        f"{skin_name} | "
                        f"Steam 429"
                    )

                    break

                # ------------------------------------------
                # PAUSA GLOBAL
                # ------------------------------------------

                if (
                    resultado is not None
                    and resultado.get("error")
                    == "global_429"
                ):
                    break

                # ------------------------------------------
                # ÚLTIMO INTENTO
                # ------------------------------------------

                if intento >= MAX_INTENTOS - 1:
                    break

                print(
                    f"[RETRY] "
                    f"{skin_name} | "
                    f"Intento "
                    f"{intento + 1}/"
                    f"{MAX_INTENTOS}"
                )

                time.sleep(
                    random.uniform(8, 15)
                )

            # ==========================================
            # CONTADOR DE SKINS
            # ==========================================

            with lock:
                skins_revisadas_total += 1
                stats_diarias["skins_revisadas"] += 1

            # ==========================================
            # RESULTADO INVÁLIDO
            # ==========================================

            if (
                resultado is None
                or resultado.get("buy_price") is None
            ):
                continue

            precio_actual = resultado["buy_price"]
            nombre_real = resultado["name"]

            from_cache = resultado.get("from_cache", False)

            origen = "CACHE" if from_cache else "STEAM"

            registrar_precio_diario(
                skin_name,
                precio_actual,
                precio_objetivo,
                from_cache
            )

            # ==========================================
            # DETECTAR CAÍDA ACELERADA
            # ==========================================

            analisis_caida = detectar_caida_acelerada(
                skin_name,
                precio_actual
            )

            print(
                f"[{origen}] "
                f"{skin_name} -> "
                f"${precio_actual:.2f} | "
                f"OBJETIVO: ${precio_objetivo:.2f} | "
                f"TTL: "
                f"{max(0, int(
                    price_cache.get(skin_name, {}).get(
                        "next_refresh", time.time()
                    ) - time.time()
                ))}s"
            )

            # ==================================================
            # REARMAR ALERTA SI EL PRECIO VOLVIÓ A BAJAR
            # ==================================================

            if precio_actual < precio_objetivo:

                with lock:
                    alerta_previa = skin_name in notificados
                    if alerta_previa:
                        del notificados[skin_name]

                if alerta_previa:
                    print(
                        f"[ALERTA REARMADA] {skin_name} | "
                        f"${precio_actual:.2f} volvió a estar "
                        f"por debajo del objetivo "
                        f"${precio_objetivo:.2f}"
                    )

                    guardar_estado()

            # ==========================================
            # ALERTA
            # ==========================================

            with lock:
                ultima_alerta = notificados.get(skin_name)

            if precio_actual >= precio_objetivo:

                # Si nunca avisamos, avisar.
                # Si ya avisamos pero el precio volvió a superar
                # el objetivo después de haber bajado, volver a avisar.
                debe_alertar = (
                    ultima_alerta is None
                    or precio_actual > ultima_alerta
                )

                if debe_alertar:

                    steam_url = (
                        "steam://openurl/"
                        "https://steamcommunity.com/market/listings/730/"
                        + requests.utils.quote(
                            nombre_real,
                            safe=""
                        )
                    )

                    datos_venta = obtener_datos_venta(skin_name)
                    with lock:
                        historial_score = copy.deepcopy(historial_precios.get(skin_name, []))
                    score_data = calcular_prioridad_oportunidad(
                        precio_actual,
                        precio_objetivo,
                        time.time(),
                        historial_score,
                    )
                    linea_prioridad = (
                        f"🧠 Prioridad de oportunidad: {score_data['score']}/100 "
                        f"({score_data['label']})\n"
                    )

                    if datos_venta:

                        pagado = datos_venta["pagado"]
                        perdida_maxima = datos_venta["perdida_maxima"]
                        neto_minimo = datos_venta["neto_minimo"]
                        precio_break_even = datos_venta["precio_break_even"]

                        neto_actual = calcular_neto_venta(precio_actual)
                        resultado_actual = neto_actual - pagado

                        if resultado_actual >= 0:
                            resultado_texto = (
                                f"🟢 Ganancia: ${resultado_actual:.2f}"
                            )
                        else:
                            resultado_texto = (
                                f"🔻 Pérdida: ${abs(resultado_actual):.2f}"
                            )

                        mensaje = (
                            f"🚨 OBJETIVO DE VENTA\n\n"
                            f"{skin_name}\n\n"
                            f"💵 Mejor Buy Order: ${precio_actual:.2f}\n"
                            f"💳 Recibís neto: ${neto_actual:.2f}\n\n"
                            f"💰 Pagaste: ${pagado:.2f}\n"
                            f"{resultado_texto}\n"
                            f"🎯 Pérdida máxima: ${perdida_maxima:.2f}\n\n"
                            f"🎯 Objetivo Buy Order: ${precio_objetivo:.2f}\n"
                            f"⚖️ Break-even: ${precio_break_even:.2f}\n"
                            f"{linea_prioridad}\n"
                            f"✅ OBJETIVO ALCANZADO\n\n"
                            f"{steam_url}"
                        )

                    else:

                        mensaje = (
                            f"🚨 OBJETIVO DE VENTA\n\n"
                            f"{skin_name}\n\n"
                            f"💵 Mejor Buy Order: ${precio_actual:.2f}\n"
                            f"🎯 Objetivo: ${precio_objetivo:.2f}\n"
                            f"{linea_prioridad}\n"
                            f"{steam_url}"
                        )

                    envio_exitoso = enviar_telegram(mensaje)

                    if envio_exitoso:
                        with lock:
                            notificados[skin_name] = precio_actual
                            stats["alertas_enviadas"] += 1
                            stats_diarias["alertas_enviadas"] += 1

                        guardar_estado()
                    else:
                        print(
                            f"[ALERTA NO CONFIRMADA] {skin_name} | "
                            "Telegram no confirmó el envío. "
                            "Se volverá a intentar en una próxima consulta."
                        )

            # ==========================================
            # ESPERA CORTA ENTRE SKINS
            # ==========================================

            time.sleep(
                random.uniform(6, 12)
            )

        # ==========================================
        # FIN DEL CICLO
        # ==========================================

        with lock:
            estado_app["ultimo_escaneo"] = datetime.now(ZONA_ARG).isoformat()
            ciclo_numero += 1

        with lock:
            stats_diarias["ciclos"] += 1

        duracion = round(
            time.time() - inicio_ciclo,
            2
        )

        ahora = time.time()

        print(
            "\n================ RESUMEN CICLO ================"
        )

        print(
            f"[INFO] Ciclo número: "
            f"{ciclo_numero}"
        )

        print(
            f"[INFO] Skins vigiladas: "
            f"{len(skins_a_vigilar)}"
        )

        print(
            f"[INFO] Skins revisadas: "
            f"{skins_revisadas_total}"
        )

        print(
            f"[INFO] Requests Steam: "
            f"{stats['requests_steam']}"
        )

        print(
            f"[INFO] Exitosas: "
            f"{stats['requests_exitosas']}"
        )

        print(
            f"[INFO] Fallidas: "
            f"{stats['requests_fallidas']}"
        )

        print(
            f"[INFO] Cache hits: "
            f"{stats['cache_hits']}"
        )

        print(
            f"[INFO] Alertas: "
            f"{stats['alertas_enviadas']}"
        )


        print(
            f"[INFO] Cache size: "
            f"{len(price_cache)}"
        )

        print(
            f"[INFO] Duración ciclo: "
            f"{duracion}s"
        )

        if stats["requests_steam"] > 0:

            promedio = (
                stats["tiempo_consultas"]
                / stats["requests_steam"]
            )

            print(
                f"[INFO] Tiempo promedio/request: "
                f"{promedio:.2f}s"
            )

        print(
            "================================================\n"
        )

        # ==========================================
        # LIMPIAR CACHE ANTIGUA
        # ==========================================

        limpiar_cache()
        guardar_estado_si_corresponde()
        
        # ==========================================
        # RESETEAR ESTADÍSTICAS DEL CICLO
        # ==========================================

        with lock:
            skins_revisadas_total = 0
            stats["requests_steam"] = 0
            stats["requests_exitosas"] = 0
            stats["requests_fallidas"] = 0
            stats["cache_hits"] = 0
            stats["alertas_enviadas"] = 0
            stats["tiempo_consultas"] = 0.0

        # ==========================================
        # ESPERA ENTRE CICLOS
        # ==========================================

        pausa = random.uniform(
            60,
            120
        )

        print(
            f"[PAUSA] Fin de ciclo. "
            f"Esperando {pausa:.0f}s..."
        )

        time.sleep(pausa)
def worker(grupo_skins, worker_id):
    """Supervisa el worker y lo recupera si una excepción inesperada lo detiene.

    La lógica original de escaneo permanece dentro de _worker_ejecucion().
    Este supervisor evita que un error aislado mate definitivamente el hilo.
    """
    while estado_app["activo"]:
        try:
            _worker_ejecucion(grupo_skins, worker_id)
            # La función original solo debería terminar cuando el bot se apaga.
            # Si termina mientras sigue activo, se registra y se vuelve a iniciar.
            if estado_app["activo"]:
                print(
                    f"[WORKER {worker_id}] La rutina terminó inesperadamente. "
                    "Se reiniciará en 15 segundos."
                )
                time.sleep(15)
        except Exception as e:
            with lock:
                estado_app["errores"] = estado_app.get("errores", 0) + 1

            print(
                f"[WORKER {worker_id}] ERROR NO CONTROLADO: "
                f"{type(e).__name__}: {e}"
            )
            print(
                f"[WORKER {worker_id}] Detalle técnico:\n"
                f"{traceback.format_exc()}"
            )

            if estado_app["activo"]:
                espera_reinicio = 15
                print(
                    f"[WORKER {worker_id}] Se recuperará automáticamente "
                    f"en {espera_reinicio} segundos."
                )
                time.sleep(espera_reinicio)


# 🔁 Ejecutar el servidor Flask en hilo separado
def iniciar_servidor():
    # Render define PORT; 8080 queda como fallback para ejecución local.
    puerto = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=puerto, threaded=True, use_reloader=False)

if __name__ == "__main__":

    print("[STARTUP] Iniciando bot con el modo Python directo.")
    print("[STARTUP] Dashboard Flask y tareas en segundo plano se iniciarán desde este proceso.")

    cargar_estado()
    _printer_load_state()

    # ==========================================
    # ESCUCHADOR DE COMANDOS DE TELEGRAM
    # ==========================================

    telegram_thread = threading.Thread(
        target=escuchar_telegram,
        daemon=True
    )

    telegram_thread.start()

    grupos = dividir_skins_en_grupos()

    print("=== DEBUG SYSTEM ===")
    print("Skins:", len(skins_a_vigilar))
    print("Grupos:", len(dividir_skins_en_grupos()))
    print("====================")

    threads = []

    for i, grupo in enumerate(grupos):
        t = threading.Thread(target=worker, args=(grupo, i))
        t.start()
        threads.append(t)

    servidor_thread = threading.Thread(target=iniciar_servidor)
    servidor_thread.start()

    for t in threads:
        t.join()
    servidor_thread.join()

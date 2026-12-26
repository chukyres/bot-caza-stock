#!/usr/bin/env python3
"""
monitor.py — Bot "caza-stock" para la novela ligera Mushoku Tensei (Panini, en español).

Revisa varias tiendas, detecta si alguno de los tomos objetivo vuelve a tener
stock y envía un correo (Gmail + contraseña de aplicación) con tomo, tienda,
precio y enlace. Guarda en state.json lo ya notificado para no repetir
alertas mientras el producto siga disponible; si se agota y vuelve, avisa de nuevo.

Plataformas soportadas (verificadas contra los sitios reales):
  * Shopify      -> /search/suggest.json  (respaldo: /products.json)
  * WooCommerce  -> /wp-json/wc/store/v1/products  (API pública de la tienda)
  * Bsale        -> buscador HTML + JSON de stock embebido en la ficha
  * Magento      -> Panini México: GraphQL (vista "mexico") + listados + fichas
  * Buscalibre   -> buscador HTML

Uso:
  python monitor.py              # ejecución normal
  python monitor.py --dry-run    # no envía correos ni modifica state.json
  python monitor.py --test-email # envía un correo de prueba y termina
  python monitor.py -v           # log detallado (muestra por qué se descarta cada producto)

Códigos de salida: 0 = OK, 1 = falló el envío de correo, 2 = fallaron TODAS las fuentes.
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import os
import random
import re
import smtplib
import sys
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ════════════════════════════════════════════════════════════════════════════
# 1. CONFIGURACIÓN  (todo lo que normalmente querrás tocar está aquí)
# ════════════════════════════════════════════════════════════════════════════

# Tomos que quieres cazar.
TOMOS_OBJETIVO: set[int] = {9, 10, 11, 12, 13, 15, 17}

# Por debajo de este precio (en CLP) se asume que es el MANGA y se descarta.
PRECIO_MINIMO_CLP = 16_500

# Algunas tiendas chilenas venden la novela como "Panini Argentina" (usa el mismo
# ISBN mexicano 978-607). Ponlo en False si SOLO quieres la etiqueta "México".
ACEPTAR_EDICION_ARGENTINA = True

# ¿Avisar también de preventas (se pueden comprar, pero llegan más adelante)?
ALERTAR_PREVENTAS = True

# Revisiones SEGUIDAS sin ver un producto con stock antes de "olvidar" su aviso
# (y volver a avisar si regresa). Una sola ausencia puede ser un fallo parcial
# (una ficha que no cargó, una búsqueda caída...), no un agotamiento real.
AUSENCIAS_PARA_OLVIDAR = 3

# GitHub desactiva los workflows programados de repos públicos tras 60 días sin
# actividad. Si state.json no ha cambiado en estos días, se guarda igual (campo
# "latido") para que el workflow haga un commit y el repo siga activo.
LATIDO_DIAS = 30

# --- Tiendas Shopify: añade más con {"nombre": ..., "url": ...} -------------
# OJO: verificado en diciembre 2026, NINGUNA de las 4 tiendas pedidas usa Shopify:
# bazarhistorias.cl, damemimanga.cl y akumetsumangastore.cl son WooCommerce, y
# tsukimangastore.cl se mudó a www.tsukimanga.cl (Bsale). Están en sus listas
# correspondientes. Esta lista queda lista para cualquier tienda Shopify que
# añadas (prueba que https://TIENDA/products.json devuelva JSON).
SHOPIFY_STORES: list[dict] = [
    # {"nombre": "Mi Tienda Shopify", "url": "https://mitienda.cl"},
]
CONSULTAS_SHOPIFY = ["mushoku tensei novela", "mushoku novela", "mushoku tensei"]
SHOPIFY_MAX_PAGINAS_PRODUCTS_JSON = 8  # respaldo si suggest.json no responde

# --- Tiendas WooCommerce (API pública Store API) ----------------------------
WOOCOMMERCE_STORES: list[dict] = [
    {"nombre": "Bazar Historias", "url": "https://bazarhistorias.cl"},
    {"nombre": "Dame Mi Manga", "url": "https://damemimanga.cl"},
    {"nombre": "Akumetsu Manga Store", "url": "https://akumetsumangastore.cl"},
]
CONSULTA_WOOCOMMERCE = "mushoku"  # búsqueda amplia: el filtrado fino se hace aquí

# --- Tiendas Bsale -----------------------------------------------------------
BSALE_STORES: list[dict] = [
    {"nombre": "Tsuki Manga Store", "url": "https://www.tsukimanga.cl"},
]
CONSULTA_BSALE = "mushoku"
BSALE_MAX_PAGINAS = 4

# --- Panini México (Magento) -------------------------------------------------
PANINI_MX = {
    "nombre": "Panini México (oficial)",
    "url": "https://tiendapanini.com.mx",
    "store_code": "mexico",            # sin esto GraphQL devuelve la tienda de Brasil
    "consulta": "mushoku tensei novela",
    "categoria_reimpresiones": "https://tiendapanini.com.mx/reimpresiones",
    "ficha_url": "https://tiendapanini.com.mx/mushoku-tensei-novela-n{tomo}",
    # False: solo se abren las fichas de tomos que GraphQL no reportó (ahorra peticiones).
    # True: se abren siempre las 9 fichas (más lento, pero doble verificación).
    "revisar_todas_las_fichas": False,
}

# --- Buscalibre Chile --------------------------------------------------------
BUSCALIBRE = {
    "nombre": "Buscalibre Chile",
    "url_busqueda": "https://www.buscalibre.cl/libros/search",
    "consultas": ["mushoku tensei novela", "reencarnacion desde cero mushoku"],
}

# --- Red ---------------------------------------------------------------------
TIMEOUT = (10, 30)          # (conexión, lectura) en segundos
PAUSA_MIN, PAUSA_MAX = 1.0, 3.0  # pausa aleatoria entre peticiones
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_6) AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/18.1 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0.0.0 Safari/537.36",
]

# --- Archivos y correo -------------------------------------------------------
STATE_FILE = Path(__file__).with_name("state.json")
SMTP_HOST, SMTP_PORT = "smtp.gmail.com", 465

# ════════════════════════════════════════════════════════════════════════════
# 2. REGLAS DE FILTRADO
# ════════════════════════════════════════════════════════════════════════════

# Al menos una debe aparecer (título, etiquetas o descripción).
CLAVES_SERIE = ["mushoku", "reencarnacion desde cero"]

# Indican novela. Si el título no dice "novela"/"novels", se exige alguna de
# estas en etiquetas/descripción Y además un precio CLP por encima del mínimo.
POSITIVOS = ["novela", "novels", "rifujin"]

# Descartan si aparecen en el TÍTULO.
NEGATIVOS_TITULO = [
    "manga", "comic", "fujikawa", "panini espana", "espana", "(esp)",
    "seven seas", "airship", "english", "en ingles", "ingles",
    "hechicero del corazon roto", "depressed magician",          # spin-off (manga)
    "mago desiludido", "segunda chance", "assinatura",            # Panini Brasil
    "coleccion", "pack", "box set", "boxset", "bundle", "figura",
    # Ediciones japonesas, francesas y estadounidenses (vistas en Bazar Historias):
    "japon", "kadokawa", "honki dasu", "francia", "frances", "bamboo",
    "(usa)", "jobless reincarnation", "roxy", "databook", "artbook", "anthology",
]
# Descartan si aparecen en título + etiquetas/categorías/editorial.
# Nota: "fujikawa" NO va aquí porque Akumetsu etiqueta TODA la serie (incluidas
# las novelas) con "YUKA FUJIKAWA"; se revisa solo en título y descripción.
NEGATIVOS_CONTEXTO = [
    "panini espana", "panini manga espana", "editoriales espanolas",
    "seven seas", "airship", "english", "en ingles",
    "novela japon", "manga japon", "productos japon", "kadokawa",
    "productos usa", "novela usa", "manga usa", "productos francia", "manga francia",
]
# Descartan si aparecen en la descripción (solo señales inequívocas de manga/inglés).
NEGATIVOS_DESCRIPCION = ["fujikawa", "seven seas", "airship"]

# Número de tomo precedido de una palabra clave: "Novela 12", "N.09", "(NOVELA) 02",
# "Vol. 9", "Tomo 10", "# 13"... `0*(\d{1,3})(?!\d)` captura el número completo, así
# que "10" nunca se lee como "1" y "19" nunca como "9"; los ceros a la izquierda se
# ignoran ("09" == 9).
_PATRON_TOMO_CLAVE = re.compile(
    r"(?<![a-z])(?:novela|novelas|novels|vol|volumen|tomo|libro|n|no|nro|num|numero)"
    r"\s*[.)\]:]*\s*[#º°]?\s*0*(\d{1,3})(?!\d)"
    r"|#\s*0*(\d{1,3})(?!\d)"
)
# Respaldo: números sueltos (sin dígitos, puntos ni comas pegados).
_PATRON_NUMERO_SUELTO = re.compile(r"(?<![\d.,])0*(\d{1,3})(?![\d.,])")
_PATRON_TITULO_NOVELA = re.compile(r"(?<![a-z])(?:novela|novelas|novels)(?![a-z])")

log = logging.getLogger("caza-stock")


# ════════════════════════════════════════════════════════════════════════════
# 3. MODELO DE DATOS Y UTILIDADES
# ════════════════════════════════════════════════════════════════════════════

@dataclass
class Oferta:
    """Un tomo objetivo encontrado en una tienda (con o sin stock)."""
    tienda: str
    titulo: str
    tomo: int
    precio: float | None
    moneda: str
    url: str
    disponible: bool
    preventa: bool = False
    edicion: str = "Desconocida"

    @property
    def clave(self) -> str:
        """Identificador estable para el anti-spam de state.json."""
        return f"{self.tienda}|tomo{self.tomo}|{self.url}"

    @property
    def precio_texto(self) -> str:
        if self.precio is None:
            return "¿?"
        if self.moneda == "CLP":
            return f"${self.precio:,.0f} CLP".replace(",", ".")
        return f"${self.precio:,.2f} {self.moneda}"


class FuenteError(Exception):
    """La fuente no pudo revisarse (caída, formato inesperado, etc.)."""


class FuenteBloqueada(FuenteError):
    """La fuente respondió con un bloqueo anti-bots (403, desafío Cloudflare...)."""


def normalizar(texto: str | None) -> str:
    """Minúsculas, sin tildes, sin HTML y con espacios colapsados."""
    if not texto:
        return ""
    texto = html.unescape(str(texto))
    texto = re.sub(r"<[^>]+>", " ", texto)
    texto = unicodedata.normalize("NFKD", texto)
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", texto).strip().lower()


def contiene(texto: str, termino: str) -> bool:
    """Busca `termino` al inicio de una palabra (así "comic" atrapa "comics",
    pero "manga" no atrapa "damemimanga")."""
    return re.search(r"(?<![a-z0-9])" + re.escape(termino), texto) is not None


def a_numero(valor) -> float | None:
    """Convierte "26000", "26000.00" o 26000 a float. None si no se puede."""
    try:
        return float(str(valor).replace(",", ""))
    except (TypeError, ValueError):
        return None


def precio_clp_desde_texto(texto: str) -> float | None:
    """"$ 23.990" -> 23990.0  (formato chileno: punto como separador de miles)."""
    m = re.search(r"\d{1,3}(?:[.\s]\d{3})+|\d+", texto or "")
    return float(re.sub(r"[.\s]", "", m.group(0))) if m else None


def pausa() -> None:
    time.sleep(random.uniform(PAUSA_MIN, PAUSA_MAX))


# ════════════════════════════════════════════════════════════════════════════
# 4. FILTRADO: ¿es un tomo objetivo de la novela en español?
# ════════════════════════════════════════════════════════════════════════════

def extraer_tomo(titulo_normalizado: str) -> int | None:
    """Devuelve el número de tomo del título, o None si es ambiguo o no hay."""
    t = re.sub(r"\(\s*\d+\s*tomos?\s*\)", " ", titulo_normalizado)  # "(6 tomos)"
    t = re.sub(r"(?<!\d)(?:19|20)\d{2}(?!\d)", " ", t)              # años
    con_clave = [int(a or b) for a, b in _PATRON_TOMO_CLAVE.findall(t)]
    if con_clave:
        return con_clave[0]
    sueltos = {int(n) for n in _PATRON_NUMERO_SUELTO.findall(t)}
    return sueltos.pop() if len(sueltos) == 1 else None


def detectar_edicion(texto_normalizado: str) -> str:
    if "argentina" in texto_normalizado:
        return "Argentina"
    if contiene(texto_normalizado, "espana") or "(esp)" in texto_normalizado:
        return "España"
    if (contiene(texto_normalizado, "mexico") or "(mx)" in texto_normalizado
            or "978607" in texto_normalizado):
        return "México"
    return "Desconocida"


def evaluar_producto(titulo: str, contexto: str = "", descripcion: str = "",
                     precio: float | None = None, moneda: str = "CLP"
                     ) -> tuple[int | None, str, str]:
    """
    Aplica todas las reglas de filtrado.
    Devuelve (tomo, edicion, motivo_de_descarte). Si tomo es None, se descarta.
      titulo      -> nombre del producto
      contexto    -> etiquetas, categorías, editorial, autor, ISBN, slug...
      descripcion -> descripción larga (solo para positivos y negativos fuertes)
    """
    t, c, d = normalizar(titulo), normalizar(contexto), normalizar(descripcion)
    todo = f"{t} {c} {d}"

    if not any(k in todo for k in CLAVES_SERIE):
        return None, "", "no es Mushoku Tensei"
    for neg in NEGATIVOS_TITULO:
        if contiene(t, neg):
            return None, "", f"título contiene '{neg}'"
    for neg in NEGATIVOS_CONTEXTO:
        if contiene(f"{t} {c}", neg):
            return None, "", f"etiquetas/editorial contienen '{neg}'"
    titulo_dice_novela = bool(_PATRON_TITULO_NOVELA.search(t))
    for neg in NEGATIVOS_DESCRIPCION:
        # Bazar Historias acredita por error a "Yuka Fujikawa (arte)" también en
        # las NOVELAS; si el título ya dice "novela", ese negativo no aplica.
        if neg == "fujikawa" and titulo_dice_novela:
            continue
        if contiene(d, neg):
            return None, "", f"descripción contiene '{neg}'"
    if "light novel" in f"{t} {c}" and "panini" not in todo and "espanol" not in todo:
        return None, "", "'light novel' sin referencia a Panini/español (edición inglesa)"

    if not _PATRON_TITULO_NOVELA.search(t):
        # Sin "novela" en el título: solo aceptamos con evidencia extra + precio de novela.
        if moneda != "CLP":
            return None, "", "el título no dice 'novela'"
        if not any(contiene(f"{c} {d}", p) for p in POSITIVOS):
            return None, "", "sin palabras clave de novela"
        if precio is None:
            return None, "", "sin 'novela' en el título y sin precio para confirmar"

    if moneda == "CLP" and precio is not None and precio < PRECIO_MINIMO_CLP:
        return None, "", f"precio {precio:.0f} CLP < {PRECIO_MINIMO_CLP} (probable manga)"

    edicion = detectar_edicion(f"{t} {c}")
    if edicion == "España":
        return None, "", "edición España"
    if edicion == "Argentina" and not ACEPTAR_EDICION_ARGENTINA:
        return None, "", "edición Argentina desactivada"

    tomo = extraer_tomo(t)
    if tomo is None:
        return None, "", "no se pudo determinar el número de tomo"
    if tomo not in TOMOS_OBJETIVO:
        return None, "", f"tomo {tomo} no es objetivo"
    return tomo, edicion, ""


def crear_oferta(tienda: str, titulo: str, url: str, disponible: bool, *,
                 contexto: str = "", descripcion: str = "", precio: float | None = None,
                 moneda: str = "CLP", preventa: bool = False,
                 edicion_por_defecto: str = "Desconocida") -> Oferta | None:
    """Evalúa un producto y, si pasa los filtros, lo convierte en Oferta."""
    tomo, edicion, motivo = evaluar_producto(titulo, contexto, descripcion, precio, moneda)
    if tomo is None:
        log.debug("   descartado: %-60.60s -> %s", html.unescape(titulo), motivo)
        return None
    if edicion == "Desconocida":
        edicion = edicion_por_defecto
    return Oferta(tienda=tienda, titulo=html.unescape(titulo).strip(), tomo=tomo,
                  precio=precio, moneda=moneda, url=url, disponible=disponible,
                  preventa=preventa, edicion=edicion)


# ════════════════════════════════════════════════════════════════════════════
# 5. CLIENTE HTTP (reintentos, timeouts, User-Agent realista, pausas)
# ════════════════════════════════════════════════════════════════════════════

class ClienteHTTP:
    def __init__(self) -> None:
        self.sesion = requests.Session()
        reintentos = Retry(
            total=3, connect=3, read=2, backoff_factor=2,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET"}),
            respect_retry_after_header=True, raise_on_status=False,
        )
        adaptador = HTTPAdapter(max_retries=reintentos)
        self.sesion.mount("https://", adaptador)
        self.sesion.mount("http://", adaptador)
        # Un mismo navegador "simulado" durante toda la ejecución (más realista
        # que cambiar de User-Agent en cada petición).
        self.sesion.headers.update({
            "User-Agent": random.choice(USER_AGENTS),
            "Accept-Language": "es-CL,es;q=0.9,en;q=0.5",
        })
        self._primera_peticion = True

    def get(self, url: str, *, params: dict | None = None,
            headers: dict | None = None, json_esperado: bool = False):
        if not self._primera_peticion:
            pausa()
        self._primera_peticion = False

        cabeceras = {"Accept": "application/json, text/javascript, */*; q=0.01" if json_esperado
                     else "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
        cabeceras.update(headers or {})
        resp = self.sesion.get(url, params=params, headers=cabeceras, timeout=TIMEOUT)
        log.debug("   GET %s -> %s", resp.url, resp.status_code)

        if self._es_bloqueo(resp):
            raise FuenteBloqueada(f"HTTP {resp.status_code} en {url} (protección anti-bots)")
        resp.raise_for_status()
        if json_esperado:
            try:
                return resp.json()
            except ValueError as exc:
                raise FuenteError(f"{url} no devolvió JSON") from exc
        return resp.text

    @staticmethod
    def _es_bloqueo(resp: requests.Response) -> bool:
        if resp.headers.get("cf-mitigated", "").lower() == "challenge":
            return True
        inicio = resp.text[:3000].lower() if resp.text else ""
        if "just a moment..." in inicio or "challenges.cloudflare.com" in inicio:
            return True
        return resp.status_code == 403


# ════════════════════════════════════════════════════════════════════════════
# 6. FUENTES
# Cada función devuelve la lista de Ofertas (tomos objetivo, con o sin stock)
# y lanza FuenteError si la tienda no pudo revisarse en absoluto.
# ════════════════════════════════════════════════════════════════════════════

# ---------- 6.1 Shopify ------------------------------------------------------

def revisar_shopify(cliente: ClienteHTTP, tienda: dict) -> list[Oferta]:
    base, nombre = tienda["url"].rstrip("/"), tienda["nombre"]
    productos: dict[str, Oferta | None] = {}
    fallos = 0

    for consulta in CONSULTAS_SHOPIFY:
        try:
            data = cliente.get(f"{base}/search/suggest.json", json_esperado=True, params={
                "q": consulta,
                "resources[type]": "product",
                "resources[limit]": 10,
                "resources[options][unavailable_products]": "last",
                "resources[options][fields]": "title,product_type,variants.title,vendor,tag",
            })
        except FuenteBloqueada:
            raise  # no tiene sentido insistir con más consultas
        except (requests.RequestException, FuenteError) as exc:
            log.warning("   suggest.json falló (%s): %s", consulta, exc)
            fallos += 1
            continue
        for p in (data.get("resources", {}).get("results", {}).get("products") or []):
            clave = str(p.get("id") or p.get("handle"))
            if clave in productos:
                continue
            tags = p.get("tags") or []
            productos[clave] = crear_oferta(
                nombre, p.get("title", ""),
                urljoin(base, (p.get("url") or f"/products/{p.get('handle')}").split("?")[0]),
                bool(p.get("available")),
                contexto=" ".join(tags if isinstance(tags, list) else [str(tags)])
                         + f" {p.get('vendor', '')} {p.get('type', '')}",
                descripcion=p.get("body", ""),
                precio=a_numero(p.get("price")),
            )

    if fallos == len(CONSULTAS_SHOPIFY):
        log.info("   suggest.json no disponible, escaneando /products.json ...")
        return _escanear_products_json(cliente, base, nombre)
    return [o for o in productos.values() if o]


def _escanear_products_json(cliente: ClienteHTTP, base: str, nombre: str) -> list[Oferta]:
    ofertas: list[Oferta] = []
    for pagina in range(1, SHOPIFY_MAX_PAGINAS_PRODUCTS_JSON + 1):
        data = cliente.get(f"{base}/products.json", json_esperado=True,
                           params={"limit": 250, "page": pagina})
        productos = data.get("products") or []
        if not productos:
            break
        for p in productos:
            if not any(k in normalizar(p.get("title")) for k in CLAVES_SERIE):
                continue
            variantes = p.get("variants") or []
            precios = [x for x in (a_numero(v.get("price")) for v in variantes) if x]
            tags = p.get("tags") or []
            o = crear_oferta(
                nombre, p.get("title", ""), f"{base}/products/{p.get('handle')}",
                any(v.get("available") for v in variantes),
                contexto=(" ".join(tags) if isinstance(tags, list) else str(tags))
                         + f" {p.get('vendor', '')} {p.get('product_type', '')}",
                descripcion=p.get("body_html", ""),
                precio=min(precios) if precios else None,
            )
            if o:
                ofertas.append(o)
    return ofertas


# ---------- 6.2 WooCommerce --------------------------------------------------

def revisar_woocommerce(cliente: ClienteHTTP, tienda: dict) -> list[Oferta]:
    base, nombre = tienda["url"].rstrip("/"), tienda["nombre"]
    ofertas: list[Oferta] = []
    for pagina in range(1, 6):
        data = cliente.get(f"{base}/wp-json/wc/store/v1/products", json_esperado=True,
                           params={"search": CONSULTA_WOOCOMMERCE, "per_page": 100, "page": pagina})
        if not isinstance(data, list):
            raise FuenteError("respuesta inesperada de la Store API")
        for p in data:
            precios = p.get("prices") or {}
            decimales = int(precios.get("currency_minor_unit") or 0)
            precio = a_numero(precios.get("price"))
            if precio is not None:
                precio /= 10 ** decimales
            etiquetas = [x.get("name", "") for x in (p.get("categories") or [])]
            etiquetas += [x.get("name", "") for x in (p.get("tags") or [])]
            etiquetas += [x.get("name", "") for x in (p.get("brands") or [])]
            texto_etiquetas = normalizar(" ".join(etiquetas))
            o = crear_oferta(
                nombre, p.get("name", ""), p.get("permalink", ""),
                bool(p.get("is_in_stock")) and bool(p.get("is_purchasable", True)),
                contexto=" ".join(etiquetas) + f" {p.get('slug', '')} {p.get('sku', '')}",
                descripcion=f"{p.get('short_description', '')} {p.get('description', '')}",
                precio=precio, moneda=precios.get("currency_code") or "CLP",
                preventa=("preventa" in texto_etiquetas or "preventa" in normalizar(p.get("name"))
                          or bool(p.get("is_on_backorder"))),
            )
            if o:
                ofertas.append(o)
        if len(data) < 100:
            break
    return ofertas


# ---------- 6.3 Bsale --------------------------------------------------------

def revisar_bsale(cliente: ClienteHTTP, tienda: dict) -> list[Oferta]:
    """Las tarjetas del buscador de Bsale NO reflejan el stock real (todas muestran
    'Agregar'), así que solo abrimos la ficha de los candidatos que pasan el filtro
    y leemos el JSON de stock embebido ("quantityAvailable")."""
    base, nombre = tienda["url"].rstrip("/"), tienda["nombre"]
    vistos: set[str] = set()
    candidatos: list[Oferta] = []

    for pagina in range(1, BSALE_MAX_PAGINAS + 1):
        sopa = BeautifulSoup(cliente.get(f"{base}/search", params={
            "search_text": CONSULTA_BSALE, "page": pagina}), "html.parser")
        nuevos = 0
        for card in sopa.select("div.bs-collection__product"):
            enlace = card.select_one("a[href]")
            if not enlace:
                continue
            url = urljoin(base, enlace["href"])
            if url in vistos:
                continue
            vistos.add(url)
            nuevos += 1
            titulo_el = card.select_one(".bs-collection__product-title")
            titulo = enlace.get("title") or (titulo_el.get_text(" ", strip=True) if titulo_el else "")
            extra = " ".join(el.get_text(" ", strip=True) for el in card.select(
                ".bs-collection__product-brand, .bs-collection__product-notice"))
            precio_el = card.select_one(".bs-collection__product-final-price")
            o = crear_oferta(nombre, titulo, url, False, contexto=extra,
                             precio=precio_clp_desde_texto(precio_el.get_text() if precio_el else ""),
                             preventa="preventa" in normalizar(f"{titulo} {extra}"))
            if o:
                candidatos.append(o)
        if nuevos == 0:
            break

    for o in candidatos:
        try:
            o.disponible = _stock_bsale(cliente.get(o.url)) is True
        except (requests.RequestException, FuenteError) as exc:
            log.warning("   no se pudo abrir la ficha %s: %s", o.url, exc)
    return candidatos


def _stock_bsale(html_ficha: str) -> bool | None:
    if re.search(r'"unlimitedStock"\s*:\s*1\b', html_ficha):
        return True
    cantidades = [float(x) for x in
                  re.findall(r'"quantityAvailable"\s*:\s*(-?\d+(?:\.\d+)?)', html_ficha)]
    if cantidades:
        return any(c > 0 for c in cantidades)
    return None  # formato desconocido -> no se asume stock


# ---------- 6.4 Panini México (Magento) --------------------------------------

def revisar_panini(cliente: ClienteHTTP, conf: dict) -> list[Oferta]:
    nombre, base = conf["nombre"], conf["url"].rstrip("/")
    por_url: dict[str, Oferta] = {}
    alguna_ok = False

    # a) GraphQL: lo más fiable (stock_status IN_STOCK / OUT_OF_STOCK).
    try:
        for o in _panini_graphql(cliente, conf):
            por_url[o.url] = o
        alguna_ok = True
    except (requests.RequestException, FuenteError) as exc:
        log.warning("   GraphQL falló (%s); usando el buscador HTML", exc)
        try:
            html_busqueda = cliente.get(f"{base}/catalogsearch/result/", params={"q": conf["consulta"]})
            for o in _panini_listado(html_busqueda, nombre):
                por_url[o.url] = o
            alguna_ok = True
        except (requests.RequestException, FuenteError) as exc2:
            log.warning("   buscador HTML también falló: %s", exc2)

    # b) Categoría de reimpresiones (por si reaparecen ahí).
    try:
        vistos: set[str] = set()
        for pagina in range(1, 6):
            html_cat = cliente.get(conf["categoria_reimpresiones"],
                                   params={"p": pagina, "product_list_limit": 36})
            urls_pagina = set(re.findall(r'class="product-item-link"\s+href="([^"]+)"', html_cat))
            if not urls_pagina - vistos:
                break
            vistos |= urls_pagina
            for o in _panini_listado(html_cat, nombre):
                por_url.setdefault(o.url, o)
        alguna_ok = True
    except (requests.RequestException, FuenteError) as exc:
        log.warning("   categoría reimpresiones falló: %s", exc)

    # c) Fichas individuales de cada tomo objetivo.
    tomos_cubiertos = {o.tomo for o in por_url.values()}
    tomos_a_revisar = (TOMOS_OBJETIVO if conf.get("revisar_todas_las_fichas")
                       else TOMOS_OBJETIVO - tomos_cubiertos)
    for tomo in sorted(tomos_a_revisar):
        try:
            o = _panini_ficha(cliente, conf, tomo)
        except (requests.RequestException, FuenteError) as exc:
            log.warning("   ficha del tomo %s falló: %s", tomo, exc)
            continue
        alguna_ok = True
        if o:
            por_url[o.url] = o  # la ficha manda: es lo que ve el comprador

    if not alguna_ok:
        raise FuenteError("no respondió ningún método (GraphQL, buscador, categoría, fichas)")
    return list(por_url.values())


def _panini_graphql(cliente: ClienteHTTP, conf: dict) -> list[Oferta]:
    consulta = (
        '{products(search:"%s",pageSize:100){items{name sku url_key url_suffix stock_status '
        'price_range{minimum_price{final_price{value currency}}}}}}' % conf["consulta"]
    )
    data = cliente.get(f"{conf['url'].rstrip('/')}/graphql", json_esperado=True,
                       params={"query": consulta},
                       headers={"Store": conf["store_code"], "Content-Type": "application/json"})
    if data.get("errors"):
        raise FuenteError(f"GraphQL: {data['errors'][0].get('message')}")
    items = (data.get("data") or {}).get("products", {}).get("items") or []
    ofertas = []
    for it in items:
        precio = (it.get("price_range") or {}).get("minimum_price", {}).get("final_price", {})
        url = f"{conf['url'].rstrip('/')}/{it.get('url_key')}{it.get('url_suffix') or ''}"
        o = crear_oferta(conf["nombre"], it.get("name", ""), url,
                         it.get("stock_status") == "IN_STOCK",
                         contexto=f"panini mexico {it.get('sku', '')}",
                         precio=a_numero(precio.get("value")),
                         moneda=precio.get("currency") or "MXN", edicion_por_defecto="México")
        if o:
            ofertas.append(o)
    return ofertas


def _panini_listado(html_listado: str, nombre: str) -> list[Oferta]:
    """Lee un listado Magento (buscador o categoría)."""
    ofertas = []
    for li in BeautifulSoup(html_listado, "html.parser").select("li.product-item"):
        enlace = li.select_one("a.product-item-link")
        if not enlace:
            continue
        precio_el = li.select_one("[data-price-amount]")
        agotado = li.select_one(".stock.unavailable") is not None
        boton = li.select_one('form[data-role="tocart-form"], button.tocart, .action.tocart')
        o = crear_oferta(nombre, enlace.get_text(" ", strip=True), enlace.get("href", ""),
                         (not agotado) and boton is not None, contexto="panini mexico",
                         precio=a_numero(precio_el["data-price-amount"]) if precio_el else None,
                         moneda="MXN", edicion_por_defecto="México")
        if o:
            ofertas.append(o)
    return ofertas


def _panini_ficha(cliente: ClienteHTTP, conf: dict, tomo: int) -> Oferta | None:
    url = conf["ficha_url"].format(tomo=tomo)
    try:
        pagina = cliente.get(url)
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 404:
            log.info("   ficha del tomo %s no existe (404): %s", tomo, url)
            return None
        raise
    estado = re.search(r'title="Disponibilidad"\s*>\s*<span>\s*([^<]+)', pagina)
    if not estado:
        log.warning("   no se encontró el estado de disponibilidad en %s", url)
        return None
    texto_estado = normalizar(estado.group(1))
    disponible = "en stock" in texto_estado or texto_estado == "disponible"

    titulo = re.search(r'<h1[^>]*class="page-title"[^>]*>\s*<span[^>]*>([^<]+)', pagina)
    precio = (re.search(r'property="product:price:amount"\s+content="([\d.]+)"', pagina)
              or re.search(r'data-price-amount="([\d.]+)"', pagina))
    return crear_oferta(conf["nombre"], titulo.group(1) if titulo else f"Mushoku Tensei Novela N.{tomo}",
                        url, disponible, contexto="panini mexico",
                        precio=a_numero(precio.group(1)) if precio else None,
                        moneda="MXN", edicion_por_defecto="México")


# ---------- 6.5 Buscalibre ---------------------------------------------------

def revisar_buscalibre(cliente: ClienteHTTP, conf: dict) -> list[Oferta]:
    nombre = conf["nombre"]
    por_url: dict[str, Oferta] = {}
    fallos = 0
    for consulta in conf["consultas"]:
        try:
            pagina = cliente.get(conf["url_busqueda"], params={"q": consulta})
        except FuenteBloqueada:
            raise
        except (requests.RequestException, FuenteError) as exc:
            log.warning("   búsqueda '%s' falló: %s", consulta, exc)
            fallos += 1
            continue
        for card in BeautifulSoup(pagina, "html.parser").select("div.box-producto"):
            enlace, titulo_el = card.select_one("a[href]"), card.select_one("h3.nombre")
            if not enlace or not titulo_el:
                continue
            isbn = card.get("data-isbn", "")
            if isbn.startswith(("9781", "9798")):  # prefijos ISBN de habla inglesa
                continue
            titulo = titulo_el.get_text(" ", strip=True)
            autor = " ".join(el.get_text(" ", strip=True) for el in card.select(".autor"))
            precio = a_numero(card.get("data-precio"))
            texto_card = normalizar(card.get_text(" "))
            disponible = (card.select_one("a.add-to-cart") is not None and bool(precio)
                          and not re.search(r"agotado|no disponible|sin stock", texto_card))
            url = urljoin(conf["url_busqueda"], enlace["href"])
            o = crear_oferta(nombre, titulo, url, disponible,
                             contexto=f"{autor} isbn {isbn}", precio=precio)
            if o:
                por_url[url] = o
    if fallos == len(conf["consultas"]):
        raise FuenteError("fallaron todas las búsquedas")
    return list(por_url.values())


def construir_fuentes() -> list[tuple[str, Callable[[ClienteHTTP], list[Oferta]]]]:
    """Lista (nombre, función) de todas las fuentes configuradas."""
    fuentes: list[tuple[str, Callable[[ClienteHTTP], list[Oferta]]]] = []
    for t in SHOPIFY_STORES:
        fuentes.append((t["nombre"], lambda c, t=t: revisar_shopify(c, t)))
    for t in WOOCOMMERCE_STORES:
        fuentes.append((t["nombre"], lambda c, t=t: revisar_woocommerce(c, t)))
    for t in BSALE_STORES:
        fuentes.append((t["nombre"], lambda c, t=t: revisar_bsale(c, t)))
    fuentes.append((PANINI_MX["nombre"], lambda c: revisar_panini(c, PANINI_MX)))
    fuentes.append((BUSCALIBRE["nombre"], lambda c: revisar_buscalibre(c, BUSCALIBRE)))
    return fuentes


# ════════════════════════════════════════════════════════════════════════════
# 7. ESTADO (anti-spam)
# ════════════════════════════════════════════════════════════════════════════

def cargar_estado(ruta: Path = STATE_FILE) -> dict:
    if not ruta.exists():
        return {"notificados": {}}
    try:
        estado = json.loads(ruta.read_text(encoding="utf-8") or "{}")
    except json.JSONDecodeError:
        log.error("state.json corrupto; se guarda copia en state.json.bak y se reinicia")
        ruta.with_suffix(".json.bak").write_text(ruta.read_text(encoding="utf-8"), encoding="utf-8")
        estado = {}
    estado.setdefault("notificados", {})
    return estado


def guardar_estado(estado: dict, ruta: Path = STATE_FILE) -> None:
    ruta.write_text(json.dumps(estado, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")


# ════════════════════════════════════════════════════════════════════════════
# 8. CORREO
# ════════════════════════════════════════════════════════════════════════════

def _credenciales() -> tuple[str, str, list[str]] | None:
    usuario = os.getenv("EMAIL_USER", "").strip()
    clave = os.getenv("EMAIL_PASS", "").replace(" ", "").strip()  # Gmail la muestra con espacios
    destino = os.getenv("EMAIL_TO", "").strip() or usuario
    if not usuario or not clave:
        log.error("Faltan EMAIL_USER / EMAIL_PASS (configúralos como GitHub Secrets).")
        return None
    return usuario, clave, [d.strip() for d in destino.split(",") if d.strip()]


def _enviar(asunto: str, texto: str, cuerpo_html: str) -> bool:
    cred = _credenciales()
    if not cred:
        return False
    usuario, clave, destinatarios = cred
    msg = MIMEMultipart("alternative")
    msg["Subject"], msg["From"], msg["To"] = asunto, usuario, ", ".join(destinatarios)
    msg.attach(MIMEText(texto, "plain", "utf-8"))
    msg.attach(MIMEText(cuerpo_html, "html", "utf-8"))
    try:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30) as smtp:
            smtp.login(usuario, clave)
            smtp.sendmail(usuario, destinatarios, msg.as_string())
    except (smtplib.SMTPException, OSError) as exc:
        log.error("No se pudo enviar el correo: %s", exc)
        return False
    log.info("Correo enviado a %s", ", ".join(destinatarios))
    return True


def enviar_alerta(ofertas: list[Oferta], claves_nuevas: set[str] | None = None) -> bool:
    """Envía TODO el stock disponible (`ofertas`) y marca con 🆕 las de `claves_nuevas`."""
    if claves_nuevas is None:
        claves_nuevas = {o.clave for o in ofertas}
    ofertas = sorted(ofertas, key=lambda o: (o.tomo, o.tienda))
    tomos_nuevos = sorted({o.tomo for o in ofertas if o.clave in claves_nuevas})
    if tomos_nuevos:
        asunto = ("📚 ¡Stock! Mushoku Tensei Novela — nuevo: tomo(s) "
                  + ", ".join(str(t) for t in tomos_nuevos))
    else:
        asunto = "📚 Stock disponible — Mushoku Tensei Novela"

    lineas = ["Todo el stock disponible ahora de los tomos que buscas (🆕 = aviso nuevo):", ""]
    filas = []
    for o in ofertas:
        estado = "PREVENTA" if o.preventa else "Disponible"
        nuevo = o.clave in claves_nuevas
        marca = "🆕 " if nuevo else ""
        fondo = " style='background:#fff8e1'" if nuevo else ""
        lineas.append(f"• {marca}Tomo {o.tomo} — {o.tienda} — {o.precio_texto} — {estado} "
                      f"(edición {o.edicion})\n  {o.titulo}\n  {o.url}\n")
        filas.append(
            f"<tr{fondo}><td style='padding:8px;font-size:20px;text-align:center'><b>{o.tomo}</b></td>"
            f"<td style='padding:8px'>{'<b>🆕 NUEVO</b><br>' if nuevo else ''}{html.escape(o.tienda)}<br>"
            f"<small style='color:#666'>{html.escape(o.titulo)}</small></td>"
            f"<td style='padding:8px;white-space:nowrap'>{html.escape(o.precio_texto)}</td>"
            f"<td style='padding:8px'>{estado}<br><small>Ed. {html.escape(o.edicion)}</small></td>"
            f"<td style='padding:8px'><a href='{html.escape(o.url, quote=True)}' "
            f"style='background:#1a73e8;color:#fff;padding:6px 12px;border-radius:4px;"
            f"text-decoration:none'>Comprar</a></td></tr>"
        )
    ahora = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lineas.append(f"Revisado: {ahora}")
    cuerpo_html = (
        "<div style='font-family:Arial,sans-serif'>"
        "<h2>📚 ¡Stock de Mushoku Tensei (novela)!</h2>"
        "<p>Todo lo disponible ahora; <b>🆕 NUEVO</b> marca lo que no se te había avisado.</p>"
        "<table border='1' cellspacing='0' style='border-collapse:collapse;border-color:#ddd'>"
        "<tr style='background:#f2f2f2'><th>Tomo</th><th>Tienda</th><th>Precio</th>"
        "<th>Estado</th><th>Enlace</th></tr>"
        + "".join(filas) +
        f"</table><p style='color:#888;font-size:12px'>Revisado: {ahora} · "
        "Solo recibes correo cuando aparece algo nuevo; cada correo incluye todo el stock del momento.</p></div>"
    )
    return _enviar(asunto, "\n".join(lineas), cuerpo_html)


def enviar_correo_prueba() -> bool:
    return _enviar("✅ Prueba del bot caza-stock Mushoku Tensei",
                   "Si lees esto, el envío de correos funciona correctamente.",
                   "<p>Si lees esto, el envío de correos <b>funciona correctamente</b>. ✅</p>")


# ════════════════════════════════════════════════════════════════════════════
# 9. ORQUESTACIÓN
# ════════════════════════════════════════════════════════════════════════════

def imprimir_resumen(ofertas: list[Oferta]) -> None:
    log.info("════════ Resumen de tomos objetivo ════════")
    for tomo in sorted(TOMOS_OBJETIVO):
        del_tomo = [o for o in ofertas if o.tomo == tomo]
        con_stock = [o for o in del_tomo if o.disponible]
        if con_stock:
            detalle = "; ".join(f"{o.tienda} {o.precio_texto}{' (preventa)' if o.preventa else ''}"
                                for o in con_stock)
            log.info("  Tomo %2d: ✅ %s", tomo, detalle)
        elif del_tomo:
            log.info("  Tomo %2d: ❌ agotado en %s", tomo, ", ".join(sorted({o.tienda for o in del_tomo})))
        else:
            log.info("  Tomo %2d: — no listado en ninguna tienda", tomo)


def ejecutar(dry_run: bool = False, enviar_todo: bool = False) -> int:
    estado = cargar_estado()
    notificados: dict = estado["notificados"]
    cliente = ClienteHTTP()

    todas: list[Oferta] = []
    fuentes_ok: set[str] = set()
    fuentes_fallidas: dict[str, str] = {}

    fuentes = construir_fuentes()
    for nombre, revisar in fuentes:
        log.info("── Revisando %s", nombre)
        try:
            ofertas = revisar(cliente)
        except FuenteBloqueada as exc:
            fuentes_fallidas[nombre] = f"bloqueada: {exc}"
            log.warning("   ⚠ %s bloqueó la petición; se omite en esta ejecución", nombre)
            continue
        except (FuenteError, requests.RequestException, ValueError, KeyError) as exc:
            fuentes_fallidas[nombre] = str(exc)
            log.warning("   ⚠ %s falló: %s", nombre, exc)
            continue
        except Exception as exc:  # una tienda rara nunca debe tumbar todo el bot
            fuentes_fallidas[nombre] = repr(exc)
            log.exception("   ⚠ error inesperado en %s", nombre)
            continue
        fuentes_ok.add(nombre)
        todas.extend(ofertas)
        log.info("   %d producto(s) objetivo, %d con stock",
                 len(ofertas), sum(o.disponible for o in ofertas))

    imprimir_resumen(todas)

    disponibles = {o.clave: o for o in todas
                   if o.disponible and (ALERTAR_PREVENTAS or not o.preventa)}
    nuevas = [o for clave, o in disponibles.items() if clave not in notificados]
    claves_nuevas = {o.clave for o in nuevas}
    if enviar_todo:
        # Modo "enviar todo": se manda TODO lo que hay con stock ahora, aunque ya
        # se hubiera avisado antes.
        nuevas = list(disponibles.values())
        if not nuevas and not dry_run and fuentes_ok:
            _enviar("📭 Mushoku Tensei Novela — sin stock ahora",
                    "Ahora mismo no hay stock de ninguno de los tomos que buscas.",
                    "<p>Ahora mismo <b>no hay stock</b> de ninguno de los tomos que buscas: "
                    + ", ".join(str(t) for t in sorted(TOMOS_OBJETIVO)) + ".</p>")
    # Avisos cuya tienda se revisó bien pero hoy no muestra el producto con stock.
    # Si la tienda falló entera, no sabemos nada y no se cuenta como ausencia.
    ausentes = [clave for clave, info in notificados.items()
                if info.get("tienda") in fuentes_ok and clave not in disponibles]

    codigo = 0
    cambios = False
    if nuevas:
        log.info("🔔 %d novedad(es) con stock: %s", len(nuevas),
                 ", ".join(f"tomo {o.tomo} @ {o.tienda}" for o in nuevas))
        if dry_run:
            log.info("   (dry-run: no se envía correo)")
        elif enviar_alerta(list(disponibles.values()), claves_nuevas):
            ahora = datetime.now(timezone.utc).isoformat(timespec="seconds")
            for o in nuevas:
                notificados[o.clave] = {"tienda": o.tienda, "tomo": o.tomo, "url": o.url,
                                        "precio": o.precio_texto, "notificado": ahora}
            cambios = True
        else:
            codigo = 1  # no se marcan como notificadas: se reintentará la próxima vez
    else:
        log.info("Sin novedades.")

    # Solo se olvida un aviso tras AUSENCIAS_PARA_OLVIDAR revisiones seguidas sin
    # stock: así un fallo parcial de la tienda no provoca un falso "volvió".
    for clave in ausentes:
        ausencias = notificados[clave].get("ausencias", 0) + 1
        if ausencias >= AUSENCIAS_PARA_OLVIDAR:
            log.info("   ↺ %s sin stock en %d revisiones seguidas; se volverá a avisar si regresa",
                     clave, ausencias)
            if not dry_run:
                notificados.pop(clave, None)
                cambios = True
        else:
            log.info("   ? %s no aparece con stock (%d/%d); se confirmará en las próximas revisiones",
                     clave, ausencias, AUSENCIAS_PARA_OLVIDAR)
            if not dry_run:
                notificados[clave]["ausencias"] = ausencias
                cambios = True

    # Si vuelve a verse con stock, se reinicia el conteo de ausencias.
    for clave in disponibles:
        if notificados.get(clave, {}).get("ausencias") and not dry_run:
            del notificados[clave]["ausencias"]
            cambios = True

    # Latido: "latido" guarda la fecha del último guardado de state.json (= último
    # commit del workflow). Si pasaron LATIDO_DIAS sin cambios, se fuerza uno.
    ahora_dt = datetime.now(timezone.utc)
    try:
        ultimo_latido = datetime.fromisoformat(estado.get("latido", ""))
    except ValueError:
        ultimo_latido = None
    if not cambios and not dry_run and (
            ultimo_latido is None or (ahora_dt - ultimo_latido).days >= LATIDO_DIAS):
        log.info("💓 Latido: %s sin cambios en state.json; se guarda para mantener activo el repo",
                 "primera vez" if ultimo_latido is None else f"{(ahora_dt - ultimo_latido).days} días")
        cambios = True

    if cambios and not dry_run:
        estado["latido"] = ahora_dt.isoformat(timespec="seconds")
        guardar_estado(estado)
        log.info("state.json actualizado")

    if fuentes_fallidas:
        log.warning("Fuentes con problemas: %s", "; ".join(f"{k} ({v})" for k, v in fuentes_fallidas.items()))
    if not fuentes_ok:
        log.error("Fallaron TODAS las fuentes.")
        return 2
    return codigo


def main() -> int:
    parser = argparse.ArgumentParser(description="Monitor de stock Mushoku Tensei (novela).")
    parser.add_argument("--dry-run", action="store_true", help="no envía correos ni guarda estado")
    parser.add_argument("--test-email", action="store_true", help="envía un correo de prueba")
    parser.add_argument("--enviar-todo", action="store_true",
                        help="envía un correo con TODO el stock disponible ahora, aunque ya se hubiera avisado")
    parser.add_argument("-v", "--verbose", action="store_true", help="log detallado")
    args = parser.parse_args()

    # UTF-8 en consola (emojis/tildes) antes de crear el handler de logging.
    for flujo in (sys.stdout, sys.stderr):
        if hasattr(flujo, "reconfigure"):
            flujo.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    if args.test_email:
        return 0 if enviar_correo_prueba() else 1
    return ejecutar(dry_run=args.dry_run, enviar_todo=args.enviar_todo)


if __name__ == "__main__":
    sys.exit(main())

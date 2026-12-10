#!/usr/bin/env python3
"""
Alertas de pisos -> Telegram.

Cada vez que se ejecuta:
  1. Descarga las páginas de búsqueda de config.json
  2. Detecta los anuncios que no había visto antes (seen.json)
  3. Aplica tus criterios (precio, habitaciones, baños, zona)
  4. Te avisa por Telegram solo de los que cumplen

Variables de entorno necesarias:
  TELEGRAM_TOKEN    token del bot (te lo da @BotFather)
  TELEGRAM_CHAT_ID  tu número de chat

Uso:
  python alertas_pisos.py          # ejecución normal
  python alertas_pisos.py --test   # envía un mensaje de prueba a Telegram
"""
import json
import os
import re
import sys
import time
import unicodedata
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

BASE = Path(__file__).parent
CONFIG = BASE / "config.json"
ESTADO = BASE / "seen.json"
MAX_FALLOS = 6        # ejecuciones seguidas fallando antes de avisarte
MAX_GUARDADOS = 2000  # anuncios recordados por portal

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "es-ES,es;q=0.9,en;q=0.5",
}

# ---------------------------------------------------------------- Telegram


def telegram(texto: str) -> None:
    token = os.environ["TELEGRAM_TOKEN"]
    chat_id = os.environ["TELEGRAM_CHAT_ID"]
    r = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data={"chat_id": chat_id, "text": texto},
        timeout=20,
    )
    r.raise_for_status()


# ------------------------------------------------------- lectura de datos

RE_PRECIO = re.compile(
    r"(?<![\d.,])(\d{1,3}(?:\.\d{3})+|\d{5,7})\s*(?:€|eur\b|euros)"
    r"|€\s*(\d{1,3}(?:\.\d{3})+|\d{5,7})",
    re.I,
)
RE_HAB = [
    re.compile(r"(?<![\d.,])(\d{1,2})\s*(?:hab\w*|dorm\w*|bed\w*|rooms?\b)", re.I),
    re.compile(r"(?:hab\w*|dorm\w*|bed\w*)\s*[:\-]?\s*(\d{1,2})\b", re.I),
]
RE_BAN = [
    re.compile(r"(?<![\d.,])(\d{1,2})\s*(?:ba[ñn]\w*|bath\w*|aseos?\b)", re.I),
    re.compile(r"(?:ba[ñn]\w*|bath\w*|aseos?)\s*[:\-]?\s*(\d{1,2})\b", re.I),
]


def leer_precios(texto: str) -> list:
    precios = []
    for m in RE_PRECIO.finditer(texto):
        valor = int((m.group(1) or m.group(2)).replace(".", ""))
        if valor >= 10000:  # descarta precios por m² y cifras sueltas
            precios.append(valor)
    return precios


def primero(regexes, texto):
    for r in regexes:
        m = r.search(texto)
        if m:
            return int(m.group(1))
    return None


def normalizar(texto: str) -> str:
    t = unicodedata.normalize("NFKD", texto)
    t = "".join(c for c in t if not unicodedata.combining(c))
    return re.sub(r"[-_/]+", " ", t.lower())


# ------------------------------------------------------------ criterios


def evaluar(anuncio: dict, sitio: dict, crit: dict):
    """Devuelve (cumple, avisos, precio, habitaciones, banos)."""
    texto, url = anuncio["texto"], anuncio["url"]
    bruto = (texto + " " + url).lower()

    # alquileres, vendidos y reservados fuera
    if re.search(r"alquil|for[- ]rent|/\s*mes|al mes", bruto):
        return False, [], None, None, None
    if re.search(r"vendid|reservad|\bsold\b|\breserved\b", bruto):
        return False, [], None, None, None

    norm = normalizar(texto + " " + url)

    if sitio.get("comprobar_zona", False):
        if not any(z in norm for z in crit["zonas"]):
            return False, [], None, None, None

    precios = leer_precios(texto)
    precio = min(precios) if precios else None
    hab = primero(RE_HAB, texto)
    ban = primero(RE_BAN, texto)

    precio_max = crit["precio_max"]
    if "orihuela" in norm:
        precio_max += crit["margen_orihuela"]

    cumple_normal = (
        (precio is None or precio <= precio_max)
        and (hab is None or hab >= crit["min_habitaciones"])
        and (ban is None or ban >= crit["min_banos"])
    )
    cumple_excepcion = (
        (precio is None or precio < crit["excepcion_precio_menor_de"])
        and (hab is None or hab >= crit["excepcion_min_habitaciones"])
        and (ban is None or ban >= crit["excepcion_min_banos"])
    )

    avisos = []
    if precio is None:
        avisos.append("no pude leer el precio")
    if hab is None:
        avisos.append("habitaciones sin confirmar")
    if ban is None:
        avisos.append("baños sin confirmar")

    return (cumple_normal or cumple_excepcion), avisos, precio, hab, ban


# ------------------------------------------------------------ descarga


def contenedor(a, patron, limpiar):
    """Sube desde el enlace hasta la 'tarjeta' que contiene solo ese anuncio."""
    mejor, nodo = a, a
    for _ in range(7):
        padre = nodo.parent
        if padre is None or padre.name in ("body", "html"):
            break
        propios = {
            limpiar(x["href"])
            for x in padre.find_all("a", href=True)
            if patron.search(limpiar(x["href"]))
        }
        if len(propios) > 1:
            break
        mejor = nodo = padre
    return mejor


def titulo_desde_url(url: str) -> str:
    trozos = [s for s in url.split("/") if s and not s.isdigit() and s not in ("en", "es")]
    return max(trozos, key=len).replace("-", " ") if trozos else url


def parsear(html: str, sitio: dict) -> list:
    soup = BeautifulSoup(html, "html.parser")
    patron = re.compile(sitio["patron_enlace"])
    base = sitio["url"]

    def limpiar(href):
        return urljoin(base, href).split("#")[0].split("?")[0]

    anuncios = {}
    for a in soup.find_all("a", href=True):
        url = limpiar(a["href"])
        if url in anuncios or not patron.search(url):
            continue
        tarjeta = contenedor(a, patron, limpiar)
        texto = " ".join(tarjeta.get_text(" ", strip=True).split())[:900]
        cab = tarjeta.find(["h1", "h2", "h3", "h4"])
        titulo = (cab.get_text(" ", strip=True) if cab else "") or " ".join(
            a.get_text(" ", strip=True).split()
        )
        anuncios[url] = {
            "url": url,
            "titulo": (titulo or titulo_desde_url(url))[:120],
            "texto": texto,
        }
    return list(anuncios.values())


def descargar(sitio: dict) -> str:
    r = requests.get(sitio["url"], headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.text


# ------------------------------------------------------------- mensaje


def formatear(anuncio, sitio, precio, hab, ban, avisos) -> str:
    datos = []
    if precio:
        datos.append(f"💶 {precio:,}".replace(",", ".") + " €")
    if hab is not None:
        datos.append(f"🛏 {hab} hab")
    if ban is not None:
        datos.append(f"🛁 {ban} baños")
    lineas = [f"🏠 Nuevo en {sitio['nombre']}", anuncio["titulo"]]
    if datos:
        lineas.append(" · ".join(datos))
    if avisos:
        lineas.append("⚠️ " + ", ".join(avisos) + " (míralo en la web)")
    lineas.append(anuncio["url"])
    return "\n".join(lineas)


# ---------------------------------------------------------------- main


def cargar_estado() -> dict:
    if ESTADO.exists():
        return json.loads(ESTADO.read_text())
    return {"vistos": {}, "fallos": {}}


def main() -> None:
    if "--test" in sys.argv:
        telegram("✅ Alertas de pisos: la conexión con Telegram funciona.")
        print("Mensaje de prueba enviado.")
        return

    config = json.loads(CONFIG.read_text())
    crit = config["criterios"]
    crit["zonas"] = [normalizar(z) for z in crit["zonas"]]
    estado = cargar_estado()
    vistos, fallos = estado["vistos"], estado["fallos"]
    avisos_enviados = 0
    portales_nuevos = 0
    registrados = 0

    for sitio in config["sitios"]:
        if not sitio.get("activo", True):
            continue
        nombre = sitio["nombre"]

        try:
            anuncios = parsear(descargar(sitio), sitio)
            if not anuncios:
                raise RuntimeError("0 anuncios encontrados (¿bloqueado o cambió la web?)")
        except Exception as e:
            fallos[nombre] = fallos.get(nombre, 0) + 1
            print(f"[{nombre}] ERROR ({fallos[nombre]}): {e}")
            if fallos[nombre] == MAX_FALLOS:
                try:
                    telegram(
                        f"⚠️ No consigo leer {nombre} desde hace un rato.\n"
                        f"Motivo: {e}\nSeguiré vigilando el resto."
                    )
                except Exception:
                    pass
            time.sleep(3)
            continue

        if fallos.get(nombre, 0) >= MAX_FALLOS:
            try:
                telegram(f"✅ {nombre} vuelve a funcionar.")
            except Exception:
                pass
        fallos[nombre] = 0

        print(f"[{nombre}] {len(anuncios)} anuncios leídos")
        ya = vistos.get(nombre)

        if ya is None:  # primera vez que vemos este portal: solo memorizar
            vistos[nombre] = [a["url"] for a in anuncios][:MAX_GUARDADOS]
            portales_nuevos += 1
            registrados += len(anuncios)
            time.sleep(3)
            continue

        conocidos = set(ya)
        for a in anuncios:
            if a["url"] in conocidos:
                continue
            cumple, avisos, precio, hab, ban = evaluar(a, sitio, crit)
            if cumple:
                try:
                    telegram(formatear(a, sitio, precio, hab, ban, avisos))
                    avisos_enviados += 1
                    time.sleep(1)
                except Exception as e:
                    print(f"  no pude enviar a Telegram: {e}")
                    continue  # no lo marco como visto: se reintenta en la próxima
            ya.append(a["url"])
        vistos[nombre] = ya[-MAX_GUARDADOS:]
        time.sleep(3)

    if portales_nuevos:
        try:
            telegram(
                f"✅ Alertas de pisos configuradas.\n"
                f"Vigilo {portales_nuevos} portal(es) y he registrado {registrados} anuncios "
                f"que ya existían (no te los envío).\n"
                f"A partir de ahora te aviso de los nuevos que cumplan tus criterios."
            )
        except Exception as e:
            print(f"No pude enviar el mensaje de bienvenida: {e}")

    ESTADO.write_text(json.dumps(estado, indent=1, ensure_ascii=False))
    print(f"Hecho. Avisos enviados: {avisos_enviados}")


if __name__ == "__main__":
    main()

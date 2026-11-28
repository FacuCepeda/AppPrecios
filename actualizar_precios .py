#!/usr/bin/env python3
"""
actualizar_precios.py: genera precios.json para la app "¿Dónde conviene?"

Baja la base diaria SEPA (Precios Claros) de los datos abiertos de Argentina,
se queda con las sucursales de tu ciudad y arma un JSON con el precio de cada
producto en cada supermercado. Solo usa la biblioteca estándar (Python 3.8+).

Ejemplos:
  python actualizar_precios.py --ciudad "General Roca" --provincia "Río Negro"
  python actualizar_precios.py --ciudad "General Roca,Allen,Cervantes" --provincia "Río Negro"
  python actualizar_precios.py --lat -39.033 --lon -67.583 --radio 8
  python actualizar_precios.py --listar-localidades --provincia "Río Negro"
  python actualizar_precios.py --zip sepa_jueves.zip --ciudad "Trelew"

De dónde baja la base:
  1. Del sitio oficial (datos.produccion.gob.ar). Funciona desde Argentina.
  2. Si el sitio oficial lo rechaza (bloquea servidores de afuera, como GitHub),
     usa la copia diaria que guarda el proyecto abierto preciazo. Abrir esa copia
     necesita Python 3.14 o el programa zstd instalado.
También podés bajar a mano el .zip del día desde
https://datos.produccion.gob.ar/dataset/sepa-precios y usar --zip.
"""
import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.request
import zipfile
from collections import Counter
from contextlib import nullcontext
from datetime import date, datetime

CKAN = os.environ.get("SEPA_CKAN", "https://datos.produccion.gob.ar/api/3/action/package_show?id=sepa-precios")
# Índice de las copias diarias de la base que guarda preciazo (github.com/catdevnull/preciazo)
INDICE = os.environ.get("SEPA_INDICE", "https://raw.githubusercontent.com/catdevnull/sepa-precios-metadata/main/index.json")
PAGINA = "https://datos.produccion.gob.ar/dataset/sepa-precios"
UA = {"User-Agent": "Mozilla/5.0 (donde-conviene/1.0)"}

PROVINCIAS = {
    "AR-C": "Ciudad Autónoma de Buenos Aires", "AR-B": "Buenos Aires", "AR-K": "Catamarca",
    "AR-H": "Chaco", "AR-U": "Chubut", "AR-X": "Córdoba", "AR-W": "Corrientes",
    "AR-E": "Entre Ríos", "AR-P": "Formosa", "AR-Y": "Jujuy", "AR-L": "La Pampa",
    "AR-F": "La Rioja", "AR-M": "Mendoza", "AR-N": "Misiones", "AR-Q": "Neuquén",
    "AR-R": "Río Negro", "AR-A": "Salta", "AR-J": "San Juan", "AR-D": "San Luis",
    "AR-Z": "Santa Cruz", "AR-S": "Santa Fe", "AR-G": "Santiago del Estero",
    "AR-V": "Tierra del Fuego", "AR-T": "Tucumán",
}
# Nombres prolijos para las banderas que en SEPA vienen en mayúsculas o sin tildes.
NOMBRES = {
    "la anonima": "La Anónima", "changomas": "ChangoMás", "chango mas": "ChangoMás",
    "hipermercado changomas": "ChangoMás", "cooperativa obrera": "Cooperativa Obrera",
    "dia": "Día", "coto": "Coto", "jumbo": "Jumbo", "vea": "Vea", "disco": "Disco",
    "carrefour": "Carrefour", "libertad": "Libertad", "toledo": "Toledo",
}


def norm(s):
    s = unicodedata.normalize("NFKD", str(s or ""))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


ABREV = {"gral": "general", "gdor": "gobernador", "pte": "presidente", "pres": "presidente",
         "sta": "santa", "sto": "santo", "pto": "puerto", "cnel": "coronel", "cdad": "ciudad",
         "ing": "ingeniero", "dr": "doctor", "tte": "teniente", "cmte": "comandante", "v": "villa"}


def lugar(s):
    """Normaliza nombres de localidades: sin tildes y con abreviaturas expandidas (Gral. Roca = General Roca)."""
    return " ".join(ABREV.get(w, w) for w in norm(s).split())


def num(s):
    s = str(s or "").strip().replace("$", "").replace(" ", "")
    if not s:
        return None
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        v = float(s)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def ident(s):
    s = unq(s)
    return (s.lstrip("0") or "0") if s.isdigit() else s


# Razones sociales largas que conviene acortar ("Cooperativa Obrera Limitada de Consumo y Vivienda").
PREFIJOS = {"cooperativa obrera": "Cooperativa Obrera", "la anonima": "La Anónima"}
UNIDADES = {"gr": "g", "grs": "g", "gramos": "g", "kgs": "kg", "kilo": "kg", "kilos": "kg",
            "lt": "l", "lts": "l", "litro": "l", "litros": "l", "cc": "ml", "cm3": "ml",
            "ea": "un", "uni": "un", "unid": "un", "und": "un", "u": "un", "unidad": "un",
            "unidades": "un", "uds": "un", "mts": "m", "mt": "m", "metro": "m", "metros": "m"}


def lindo(nombre):
    n = str(nombre or "").strip()
    k = re.sub(r"^(hipermercados?|hiper) ", "", norm(n))
    if k in NOMBRES:
        return NOMBRES[k]
    for pre, bonito in PREFIJOS.items():
        if k.startswith(pre + " "):
            return bonito
    if k != norm(n):
        n = n.split(" ", 1)[1]
    return n.title() if n.isupper() else n


def unq(s):
    s = str(s or "").strip()
    if len(s) >= 2 and s[0] == s[-1] == '"':
        s = s[1:-1].replace('""', '"')
    return s


def texto(s):
    s = re.sub(r"\s+", " ", unq(s))
    letras = [c for c in s if c.isalpha()]
    if letras and sum(c.isupper() for c in letras) / len(letras) > 0.8:
        s = s[:1].upper() + s[1:].lower()  # "AZUCAR LEDESMA, 1 KG" -> "Azucar ledesma, 1 kg"
    return s


def km(la1, lo1, la2, lo2):
    p = math.pi / 180
    a = (math.sin((la2 - la1) * p / 2) ** 2
         + math.cos(la1 * p) * math.cos(la2 * p) * math.sin((lo2 - lo1) * p / 2) ** 2)
    return 12742 * math.asin(math.sqrt(a))


def prov_nombre(v):
    v = str(v or "").strip()
    return PROVINCIAS.get(v.upper(), v)


# ---------------------------------------------------------------- descarga

def bajar(url, destino):
    tmp = destino + ".parcial"
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as r, open(tmp, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        bajado, t0 = 0, time.time()
        while True:
            bloque = r.read(1 << 20)
            if not bloque:
                break
            f.write(bloque)
            bajado += len(bloque)
            if time.time() - t0 > 2:
                t0 = time.time()
                pct = f" ({bajado * 100 // total}%)" if total else ""
                print(f"  {bajado >> 20} MB{pct}", flush=True)
    os.replace(tmp, destino)
    print(f"  listo: {bajado >> 20} MB")


def descargar_gobierno(cache):
    print("Buscando la base SEPA más reciente en datos.produccion.gob.ar …")
    with urllib.request.urlopen(urllib.request.Request(CKAN, headers=UA), timeout=60) as r:
        pkg = json.load(r)["result"]
    recursos = [x for x in pkg.get("resources", [])
                if (x.get("url") or "").lower().split("?")[0].endswith(".zip")
                or (x.get("format") or "").lower() == "zip"]
    if not recursos:
        raise RuntimeError("el dataset no tiene archivos .zip")

    def fecha_de(x):
        m = re.search(r"\d{4}-\d{2}-\d{2}", " ".join(str(x.get(k) or "") for k in ("name", "description", "url")))
        return (m.group(0) if m else "", x.get("last_modified") or x.get("created") or "")

    rec = max(recursos, key=fecha_de)
    fecha = fecha_de(rec)[0] or (rec.get("last_modified") or "")[:10] or date.today().isoformat()
    destino = os.path.join(cache, f"sepa_{fecha}.zip")
    if os.path.exists(destino) and os.path.getsize(destino) > 0:
        print(f"Ya tenía la base del {fecha} en {destino}")
        return destino, fecha
    print(f"Descargando «{rec.get('name') or rec['url']}» (puede pesar varios cientos de MB) …")
    bajar(rec["url"], destino)
    return destino, fecha


def extraer_zst(archivo, carpeta):
    os.makedirs(carpeta, exist_ok=True)
    if sys.version_info >= (3, 14):
        import tarfile
        with tarfile.open(archivo, "r:zst") as t:
            t.extractall(carpeta, filter="data")
        return
    if shutil.which("zstd") and shutil.which("tar"):
        subprocess.run(["tar", "--use-compress-program=zstd -d --long=31", "-xf", archivo, "-C", carpeta], check=True)
        return
    raise RuntimeError("para abrir la copia hace falta Python 3.14 o el programa zstd")


def descargar_copia(cache):
    print("Buscando la copia diaria de la base en el archivo de preciazo …")
    with urllib.request.urlopen(urllib.request.Request(INDICE, headers=UA), timeout=60) as r:
        indice = json.load(r)
    fechas = [k for k, v in indice.items() if re.fullmatch(r"\d{4}-\d{2}-\d{2}", k) and any(e.get("link") for e in v)]
    if not fechas:
        raise RuntimeError("el índice de copias está vacío")
    fecha = max(fechas)
    link = next(e["link"] for e in indice[fecha] if e.get("link"))
    carpeta = os.path.join(cache, f"sepa_{fecha}")
    if os.path.exists(os.path.join(carpeta, ".completo")):
        print(f"Ya tenía la copia del {fecha} en {carpeta}")
        return carpeta, fecha
    archivo = carpeta + ".tar.zst"
    print(f"Descargando la copia del {fecha} …")
    bajar(link, archivo)
    print("Descomprimiendo …")
    shutil.rmtree(carpeta, ignore_errors=True)
    extraer_zst(archivo, carpeta)
    open(os.path.join(carpeta, ".completo"), "w").close()
    os.remove(archivo)
    return carpeta, fecha


def descargar(cache, fuente="auto"):
    os.makedirs(cache, exist_ok=True)
    if fuente in ("auto", "gobierno"):
        try:
            return descargar_gobierno(cache)
        except Exception as e:
            if fuente == "gobierno":
                raise
            print(f"El sitio oficial no respondió ({e}). Pruebo con la copia diaria.")
    return descargar_copia(cache)


# ---------------------------------------------------------------- lectura SEPA

class Carpeta:
    """Permite recorrer una carpeta ya descomprimida como si fuera un zip."""

    def __init__(self, raiz):
        self.filename = raiz
        self.raiz = raiz

    def namelist(self):
        nombres = []
        for base, _, archivos in os.walk(self.raiz):
            for a in archivos:
                nombres.append(os.path.relpath(os.path.join(base, a), self.raiz).replace(os.sep, "/"))
        return sorted(nombres)

    def open(self, nombre):
        return open(os.path.join(self.raiz, *nombre.split("/")), "rb")


def paquetes(zf, tmpdir):
    """Recorre el zip (y los zips que tenga adentro) y devuelve cada paquete
    SEPA: una carpeta con comercio.csv, sucursales.csv y productos.csv."""
    grupos = {}
    for n in zf.namelist():
        carpeta, _, base = n.rpartition("/")
        base = base.lower()
        if base in ("comercio.csv", "sucursales.csv", "productos.csv"):
            grupos.setdefault(carpeta, {})[base[:-4]] = n
    for carpeta, archivos in grupos.items():
        if "sucursales" in archivos and "productos" in archivos:
            yield carpeta or zf.filename, zf, archivos
    for n in zf.namelist():
        if not n.lower().endswith(".zip"):
            continue
        fd, ruta = tempfile.mkstemp(suffix=".zip", dir=tmpdir)
        os.close(fd)
        try:
            with zf.open(n) as src, open(ruta, "wb") as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
            with zipfile.ZipFile(ruta) as interno:
                yield from paquetes(interno, tmpdir)
        except zipfile.BadZipFile:
            print(f"  aviso: {n} no es un zip válido, lo salteo")
        finally:
            try:
                os.remove(ruta)
            except OSError:
                pass


def filas(zf, nombre):
    """Devuelve (encabezados, iterador de filas) de un CSV dentro del zip."""
    with zf.open(nombre) as f:
        muestra = f.read(65536)
    enc = "utf-8"
    try:
        muestra.decode("utf-8")
    except UnicodeDecodeError as e:
        if e.start < len(muestra) - 4:
            enc = "latin-1"
    primera = muestra.decode(enc, errors="replace").lstrip("﻿").splitlines()[:1]
    primera = primera[0] if primera else ""
    sep = max("|,;\t", key=primera.count)
    cab = [unq(c).lower() for c in primera.split(sep)]

    def gen():
        import csv
        import io
        with zf.open(nombre) as f:
            txt = io.TextIOWrapper(f, encoding=enc, errors="replace", newline="")
            txt.readline()  # encabezado
            n = len(cab)
            if sep == "|":
                for linea in txt:
                    fila = linea.rstrip("\r\n").split("|")
                    if len(fila) >= n - 2:  # saltea el pie "Última actualización" y líneas vacías
                        yield [unq(c) for c in fila]
            else:
                for fila in csv.reader(txt, delimiter=sep):
                    if len(fila) >= n - 2:
                        yield fila
    return cab, gen()


def col(cab, *nombres):
    for nombre in nombres:
        for i, c in enumerate(cab):
            if c == nombre:
                return i
    for nombre in nombres:
        for i, c in enumerate(cab):
            if c.endswith(nombre):
                return i
    return None


def val(fila, i):
    return fila[i] if i is not None and i < len(fila) else ""


# ---------------------------------------------------------------- proceso

class Filtro:
    def __init__(self, a):
        self.ciudades = [lugar(c) for c in (a.ciudad or "").split(",") if lugar(c)]
        self.prov = norm(a.provincia) if a.provincia else None
        self.lat, self.lon, self.radio = a.lat, a.lon, a.radio

    def prov_ok(self, p):
        return not self.prov or self.prov in (norm(p), norm(prov_nombre(p)))

    def ok(self, loc, prov, la, lo):
        if not self.prov_ok(prov):
            return False
        if self.lat is not None and la is not None and lo is not None:
            if km(self.lat, self.lon, la, lo) <= self.radio:
                return True
        n = lugar(loc)
        if not n:
            return False
        for c in self.ciudades:
            # "General Roca" acepta "GRAL. ROCA", "General Roca (RN)" y también "Roca" a secas
            if c == n or re.search(r"\b" + re.escape(c) + r"\b", n):
                return True
            if len(n) >= 4 and re.search(r"\b" + re.escape(n) + r"\b", c):
                return True
        return False


def procesar(ruta_zip, filtro, listar=False):
    supers, suc_cant, productos, localidades, fechas = {}, Counter(), {}, Counter(), []
    visibles, tiendas = {}, {}
    fuente = nullcontext(Carpeta(ruta_zip)) if os.path.isdir(ruta_zip) else zipfile.ZipFile(ruta_zip)
    with tempfile.TemporaryDirectory() as tmp, fuente as zf:
        for nombre, z, arch in paquetes(zf, tmp):
            banderas = {}
            if "comercio" in arch:
                cab, it = filas(z, arch["comercio"])
                ic, ib = col(cab, "id_comercio"), col(cab, "id_bandera")
                inb, irs = col(cab, "comercio_bandera_nombre"), col(cab, "comercio_razon_social")
                ifa, iurl = col(cab, "comercio_ultima_actualizacion"), col(cab, "comercio_bandera_url")
                for f in it:
                    web = val(f, iurl).strip()
                    if web and not web.lower().startswith("http"):
                        web = "https://" + web
                    banderas[(ident(val(f, ic)), ident(val(f, ib)))] = (lindo(val(f, inb) or val(f, irs)), web)
                    m = re.search(r"\d{4}-\d{2}-\d{2}", val(f, ifa))
                    if m:
                        fechas.append(m.group(0))

            cab, it = filas(z, arch["sucursales"])
            ic, ib, isu = col(cab, "id_comercio"), col(cab, "id_bandera"), col(cab, "id_sucursal")
            iloc, ipr = col(cab, "sucursales_localidad"), col(cab, "sucursales_provincia")
            ila, ilo = col(cab, "sucursales_latitud"), col(cab, "sucursales_longitud")
            ica, inu = col(cab, "sucursales_calle"), col(cab, "sucursales_numero")
            elegidas = {}
            for f in it:
                loc, prov = val(f, iloc), val(f, ipr)
                if listar:
                    if filtro.prov_ok(prov) and norm(loc):
                        k = (lugar(loc), norm(prov_nombre(prov)))
                        visibles.setdefault(k, (texto(loc), prov_nombre(prov)))
                        localidades[visibles[k]] += 1
                    continue
                la, lo = num(val(f, ila)), num(val(f, ilo))
                if filtro.ok(loc, prov, la, lo):
                    c, b = ident(val(f, ic)), ident(val(f, ib))
                    sname, web = banderas.get((c, b)) or (f"Comercio {c}", "")
                    s = supers.setdefault(sname, len(supers))
                    elegidas[(c, b, ident(val(f, isu)))] = s
                    suc_cant[s] += 1
                    t = tiendas.setdefault(s, {"web": web, "suc": []})
                    numero = val(f, inu).strip()
                    calle = texto(val(f, ica)).title() if val(f, ica).isupper() else texto(val(f, ica))
                    dire = " ".join(x for x in (calle, "" if numero in ("", "0", "S/N", "s/n") else numero) if x)
                    t["suc"].append({k: v for k, v in (("d", dire or "Sin dirección"), ("loc", texto(loc).title() if loc.isupper() else texto(loc)),
                                                         ("la", la), ("lo", lo)) if v not in (None, "")})
            if listar or not elegidas:
                continue
            nombres_aca = sorted({k for k, v in supers.items() if v in set(elegidas.values())})
            print(f"  · {', '.join(nombres_aca)}: {len(elegidas)} sucursal(es) en tu zona")

            cab, it = filas(z, arch["productos"])
            ic, ib, isu = col(cab, "id_comercio"), col(cab, "id_bandera"), col(cab, "id_sucursal")
            ipd, iean = col(cab, "id_producto"), col(cab, "productos_ean")
            ides, imar = col(cab, "productos_descripcion"), col(cab, "productos_marca")
            ican = col(cab, "productos_cantidad_presentacion")
            iuni = col(cab, "productos_unidad_medida_presentacion")
            ipl = col(cab, "productos_precio_lista")
            ip1, il1 = col(cab, "productos_precio_unitario_promo1"), col(cab, "productos_leyenda_promo1")
            ip2, il2 = col(cab, "productos_precio_unitario_promo2"), col(cab, "productos_leyenda_promo2")
            if None in (ic, ib, isu, ipd, ipl):
                print(f"  aviso: {nombre}/productos.csv no tiene las columnas esperadas, lo salteo")
                continue
            for f in it:
                s = elegidas.get((ident(val(f, ic)), ident(val(f, ib)), ident(val(f, isu))))
                if s is None:
                    continue
                precio = num(val(f, ipl))
                if not precio or precio <= 0 or precio > 1e9:
                    continue
                pid = ident(val(f, ipd))
                es_ean = val(f, iean).strip() in ("1", "true", "True", "S", "s")
                clave = pid if es_ean else f"{s}:{pid}"
                p = productos.get(clave)
                desc, marca = texto(val(f, ides)), texto(val(f, imar))
                if p is None:
                    uni = val(f, iuni).strip().lower().rstrip(".")
                    p = productos[clave] = {
                        "e": clave, "d": desc, "ds": {desc}, "m": marca,
                        "c": num(val(f, ican)), "u": UNIDADES.get(uni, uni), "p": {}}
                elif desc not in p["ds"]:
                    # cada cadena describe distinto el mismo producto: nos quedamos con la más completa
                    p["ds"].add(desc)
                    if len(desc) > len(p["d"]):
                        uni = val(f, iuni).strip().lower().rstrip(".")
                        cant = num(val(f, ican))
                        p["d"] = desc
                        if cant and uni:  # la presentación viene de la misma cadena que la descripción
                            p["c"], p["u"] = cant, UNIDADES.get(uni, uni)
                if marca and (not p["m"] or norm(p["m"]) == "sin marca"):
                    p["m"] = marca
                promo, ley = None, None
                for ip, il in ((ip1, il1), (ip2, il2)):
                    pp = num(val(f, ip))
                    if pp and 0 < pp < precio and (promo is None or pp < promo):
                        promo, ley = pp, texto(val(f, il))
                actual = p["p"].get(s)
                if actual is None or precio < actual[0]:
                    p["p"][s] = [precio, promo, ley]
    return supers, suc_cant, productos, localidades, (max(fechas) if fechas else None), tiendas


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="Genera precios.json con los precios SEPA de tu ciudad.")
    ap.add_argument("--ciudad", help='localidad tal como figura en SEPA; varias separadas por coma: "Neuquén,Plottier"')
    ap.add_argument("--provincia", help='para desambiguar, por ejemplo "Río Negro" o "AR-R"')
    ap.add_argument("--lat", type=float, help="latitud de tu casa (alternativa a --ciudad)")
    ap.add_argument("--lon", type=float, help="longitud de tu casa")
    ap.add_argument("--radio", type=float, default=8, help="radio en km alrededor de lat/lon (por defecto 8)")
    ap.add_argument("--zip", help="usar un .zip de SEPA ya descargado (o una carpeta ya descomprimida)")
    ap.add_argument("--fuente", choices=["auto", "gobierno", "copia"], default="auto",
                    help="de dónde bajar la base: auto (oficial y, si falla, la copia), gobierno o copia")
    ap.add_argument("--salida", default="precios.json", help="archivo a generar (por defecto precios.json)")
    ap.add_argument("--cache", default="sepa_cache", help="carpeta donde guardar el zip descargado")
    ap.add_argument("--lugar", help="nombre a mostrar en la app (por defecto, la ciudad)")
    ap.add_argument("--minimo-supers", type=int, default=1,
                    help="guardar solo productos que estén en al menos N súper (achica el archivo)")
    ap.add_argument("--listar-localidades", action="store_true",
                    help="muestra cómo figuran las localidades en SEPA y sale")
    a = ap.parse_args()
    if (a.lat is None) != (a.lon is None):
        ap.error("--lat y --lon van juntos")
    if not (a.ciudad or a.lat is not None or a.listar_localidades):
        ap.error('indicá --ciudad "Tu ciudad", o --lat/--lon, o --listar-localidades')

    if a.zip:
        ruta, fecha = a.zip, None
    else:
        try:
            ruta, fecha = descargar(a.cache, a.fuente)
        except Exception as e:
            print(f"\nNo pude descargar la base automáticamente ({e}).")
            print(f"Bajá a mano el .zip más reciente desde {PAGINA}")
            print('y corré:  python actualizar_precios.py --zip ARCHIVO.zip --ciudad "Tu ciudad"')
            sys.exit(1)

    filtro = Filtro(a)
    print("Leyendo sucursales y precios …")
    supers, suc_cant, productos, localidades, fecha_sepa, tiendas = procesar(ruta, filtro, a.listar_localidades)

    if a.listar_localidades:
        print(f"\n{'Sucursales':>10}  Localidad (provincia)")
        for (loc, prov), n in localidades.most_common(300):
            print(f"{n:>10}  {loc} ({prov})")
        return

    if not supers:
        print("\nNo encontré sucursales con ese filtro. Probá con --listar-localidades "
              "para ver cómo está escrita tu ciudad en SEPA.")
        sys.exit(2)

    nombres = [None] * len(supers)
    for n, i in supers.items():
        nombres[i] = n
    lista = []
    for p in productos.values():
        if len(p["p"]) < a.minimo_supers:
            continue
        precios = []
        for s, (pl, pr, ley) in sorted(p["p"].items(), key=lambda kv: kv[1][0]):
            x = [s, round(pl, 2)]
            if pr:
                x += [round(pr, 2), ley or "Promo"]
            precios.append(x)
        q = {"e": p["e"], "d": p["d"] or "Producto sin nombre", "p": precios}
        if p["m"]:
            q["m"] = p["m"]
        # palabras de las otras descripciones, para que la búsqueda las encuentre igual
        vistas = set(norm(p["d"] + " " + p["m"]).split())
        extra = {w for x in p["ds"] for w in norm(x).split()
                 if len(w) >= 3 and not w.isdigit() and w not in vistas}
        if extra:
            q["a"] = " ".join(sorted(extra))
        if p["c"] and p["u"]:
            q["c"], q["u"] = p["c"], p["u"]
        if re.search(r"\b(x|por)\s*(kg|kilo)\b|\ba granel\b", p["d"], re.I):
            q["w"] = 1  # se vende por peso: la app suma de a medio kilo
        lista.append(q)
    lista.sort(key=lambda q: (-len(q["p"]), q["d"]))

    salida = {
        "v": 1,
        "lugar": a.lugar or (a.ciudad.split(",")[0].strip() if a.ciudad else "Mi zona"),
        "fecha": fecha_sepa or fecha or date.today().isoformat(),
        "generado": datetime.now().isoformat(timespec="minutes"),
        "fuente": "SEPA - Precios Claros, Secretaría de Comercio (datos abiertos)",
        "supers": nombres,
        "sucursales": [suc_cant[i] for i in range(len(nombres))],
        "tiendas": [tiendas.get(i, {"web": "", "suc": []}) for i in range(len(nombres))],
        "productos": lista,
    }
    with open(a.salida, "w", encoding="utf-8") as f:
        json.dump(salida, f, ensure_ascii=False, separators=(",", ":"))

    comparables = sum(1 for q in lista if len(q["p"]) > 1)
    print(f"\nListo: {a.salida} ({os.path.getsize(a.salida) / 1e6:.1f} MB)")
    print(f"  {len(lista)} productos, {comparables} en más de un súper")
    for i, n in enumerate(nombres):
        cant = sum(1 for q in lista if any(x[0] == i for x in q["p"]))
        print(f"  {n}: {suc_cant[i]} sucursal(es), {cant} productos")
    print("Ahora abrí la app y cargá ese archivo.")


if __name__ == "__main__":
    main()

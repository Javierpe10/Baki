"""Extrae el contenido de casi cualquier archivo para que Claude pueda leerlo.

Devuelve texto, imágenes o ambos. Nada se ejecuta: ni macros, ni programas.
Principio: no perder contenido en silencio. Lo que no se puede interpretar, o
solo se ve en una imagen, se dice o se muestra.
"""

import base64
import io
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import threading
import zipfile
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from html import unescape
from pathlib import Path, PurePosixPath
from typing import Callable, NamedTuple
from xml.etree import ElementTree as ET

MAX_BYTES = 100_000_000  # tamaño máximo que se abre para leer
MAX_DESCOMPRIMIDO = 300_000_000  # frente a «bombas» ZIP
MAX_EXTRAIDO = 5_000_000  # caracteres extraídos de un archivo
MAX_LADO = 1568  # Claude reduce por encima de este tamaño
IMAGENES_POR_LECTURA = 6
PDF_CORTO = 6  # hasta estas páginas, un PDF se ve además de leerse
TEXTO_POR_TRAMO = 35_000  # texto de PDF por lectura

IMAGENES = {".png", ".jpg", ".jpeg", ".jfif", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".heif", ".avif", ".ico"}

_pdfium = threading.RLock()  # PDFium no admite varios hilos a la vez
_office = threading.Lock()


class NoLegible(Exception):
    """El archivo no se puede interpretar. El mensaje es para el usuario."""


class Lectura(NamedTuple):
    texto: str
    imagenes: tuple[bytes, ...] = ()  # JPEG
    siguiente: int | None = None  # solo en lecturas por páginas
    por_paginas: bool = False


# ---------------------------------------------------------------- utilidades

def decodificar(datos: bytes) -> str | None:
    """Texto en UTF-8, UTF-16 o Windows-1252; None si es binario."""
    if datos.startswith((b"\xff\xfe", b"\xfe\xff")):
        return datos.decode("utf-16", errors="replace")
    muestra = datos[:8192]
    if b"\x00" in muestra:
        # UTF-16 sin marca: un cero en casi cada segundo byte.
        for inicio, cod in ((1, "utf-16-le"), (0, "utf-16-be")):
            alternos = muestra[inicio::2]
            if alternos and alternos.count(0) > len(alternos) * 0.8 and b"\x00" not in muestra[1 - inicio::2]:
                return datos.decode(cod, errors="replace")
        return None
    try:
        texto = datos.decode("utf-8-sig")
    except UnicodeDecodeError:
        texto = datos.decode("cp1252", errors="replace")
    raros = sum(1 for c in texto[:8192] if (ord(c) < 32 and c not in "\r\n\t\f\x1b") or c == "\ufffd")
    return None if raros > len(texto[:8192]) * 0.02 else texto


def _abrir_zip(datos: bytes) -> zipfile.ZipFile:
    z = zipfile.ZipFile(io.BytesIO(datos))
    if sum(i.file_size for i in z.infolist()) > MAX_DESCOMPRIMIDO:
        raise NoLegible("El archivo ocupa demasiado al descomprimirlo; no se abre por seguridad.")
    return z


def _local(e: ET.Element) -> str:
    return e.tag.rpartition("}")[2] if isinstance(e.tag, str) else ""


def _attr(e: ET.Element, nombre: str) -> str | None:
    return next((v for k, v in e.attrib.items() if k.rpartition("}")[2] == nombre), None)


def _relaciones(z: zipfile.ZipFile, parte: str) -> dict[str, str]:
    """Id de relación → ruta dentro del ZIP (o URL si es externa)."""
    p = PurePosixPath(parte)
    try:
        raiz = ET.fromstring(z.read(f"{p.parent}/_rels/{p.name}.rels"))
    except KeyError:
        return {}
    salida = {}
    for r in raiz:
        destino = r.get("Target", "")
        if r.get("TargetMode") != "External":
            destino = destino.lstrip("/") if destino.startswith("/") else os.path.normpath(f"{p.parent}/{destino}").replace("\\", "/")
        salida[r.get("Id", "")] = destino
    return salida


def _tabla(filas: list[list[str]]) -> str:
    return "\n".join("| " + " | ".join(c.replace("\n", " / ").replace("|", "¦") for c in f) + " |" for f in filas)


def _grafico(xml: bytes) -> str:
    """Datos de un gráfico de Office: título, series y valores."""
    def puntos(nodo):
        if nodo is None:
            return {}
        return {p.get("idx"): "".join(v.text or "" for v in p.iter() if _local(v) == "v") for p in nodo.iter() if _local(p) == "pt"}

    raiz = ET.fromstring(xml)
    titulo = next((n for n in raiz.iter() if _local(n) == "title"), None)
    nombre = "".join(t.text or "" for t in titulo.iter() if _local(t) == "t") if titulo is not None else ""
    lineas = [f"[gráfico{': ' + nombre if nombre else ''}]"]
    for serie in (n for n in raiz.iter() if _local(n) == "ser"):
        hijos = {_local(h): h for h in serie}
        cat = puntos(hijos.get("cat", hijos.get("xVal")))
        val = puntos(hijos.get("val", hijos.get("yVal")))
        etiqueta = " ".join(puntos(hijos.get("tx")).values()) or "Serie"
        lineas.append(f"{etiqueta}: " + "; ".join(f"{cat.get(i, i)} = {v}" for i, v in val.items()))
    return "\n".join(lineas)


# ---------------------------------------------------------------- imágenes

def a_jpeg(imagen, caja: tuple | None = None) -> bytes:
    from PIL import Image

    if caja:
        imagen = imagen.crop(caja)
    if imagen.mode in ("I;16", "I", "F"):
        minimo, maximo = imagen.getextrema()
        imagen = imagen.convert("F").point(lambda v: (v - minimo) * 255 / ((maximo - minimo) or 1)).convert("L")
    imagen = imagen.copy()
    if imagen.mode in ("RGBA", "LA", "P", "PA"):
        # Fondo blanco: un logo negro sobre transparente no debe quedar negro sobre negro.
        imagen = imagen.convert("RGBA")
        fondo = Image.new("RGB", imagen.size, "white")
        fondo.paste(imagen, mask=imagen.getchannel("A"))
        imagen = fondo
    imagen = imagen.convert("RGB")
    imagen.thumbnail((MAX_LADO, MAX_LADO), Image.LANCZOS)
    salida = io.BytesIO()
    imagen.save(salida, "JPEG", quality=90)
    return salida.getvalue()


def _caja(zona: str, ancho: int, alto: int) -> tuple | None:
    """«x1,y1,x2,y2» en porcentaje → píxeles."""
    if not zona:
        return None
    try:
        x1, y1, x2, y2 = (min(100.0, max(0.0, float(v))) for v in zona.split(","))
    except ValueError:
        raise NoLegible("La zona debe ser «x1,y1,x2,y2» en porcentaje, por ejemplo «0,0,50,50».") from None
    if x2 - x1 < 1 or y2 - y1 < 1:
        raise NoLegible("La zona es demasiado pequeña o está al revés.")
    return (int(ancho * x1 / 100), int(alto * y1 / 100), int(ancho * x2 / 100), int(alto * y2 / 100))


def _trozos(ancho: int, alto: int) -> list[tuple]:
    """Divide las imágenes muy alargadas: encogidas enteras no se podría leer la letra."""
    largo, corto = max(ancho, alto), min(ancho, alto)
    if largo <= MAX_LADO or largo < corto * 2.2:
        return [(0, 0, ancho, alto)]
    paso = int(max(corto * 1.4, min(MAX_LADO, largo)) if corto < MAX_LADO else corto * 1.4)
    solape = paso // 12  # para no cortar una línea de texto entre dos trozos
    cortes, inicio = [], 0
    while True:
        fin = min(inicio + paso, largo)
        cortes.append((inicio, fin))
        if fin == largo:
            break
        inicio = fin - solape
    return [(0, a, ancho, b) if alto >= ancho else (a, 0, b, alto) for a, b in cortes]


def _imagen(datos: bytes, desde: int, zona: str) -> Lectura:
    from PIL import Image, ImageOps, ImageSequence
    from pillow_heif import register_heif_opener

    register_heif_opener()
    with Image.open(io.BytesIO(datos)) as im:
        formato, cuadros = im.format, getattr(im, "n_frames", 1)
        if formato == "TIFF" and cuadros > 1:
            fin = min(desde + IMAGENES_POR_LECTURA, cuadros)
            if desde >= cuadros:
                raise NoLegible(f"La imagen solo tiene {cuadros} páginas.")
            hojas = tuple(
                a_jpeg(ImageOps.exif_transpose(h), _caja(zona, *h.size))
                for i, h in enumerate(ImageSequence.Iterator(im)) if desde <= i < fin
            )
            return Lectura(f"Imagen TIFF de {cuadros} páginas. Se muestran de la {desde + 1} a la {fin}.",
                           hojas, fin if fin < cuadros else None, True)
        info = f"Imagen {formato}, {im.width}×{im.height} píxeles."
        if cuadros > 1:
            info += f" Es una animación de {cuadros} fotogramas; se muestra el primero."
        im = ImageOps.exif_transpose(im)
        if zona:
            return Lectura(f"{info} Se muestra la zona {zona} (%).", (a_jpeg(im, _caja(zona, *im.size)),), None, True)
        trozos = _trozos(*im.size)
        if desde >= len(trozos):
            raise NoLegible("No queda más imagen.")
        fin = min(desde + IMAGENES_POR_LECTURA, len(trozos))
        if len(trozos) > 1:
            info += f" Es muy alargada: va en {len(trozos)} trozos seguidos con un poco de solape; aquí del {desde + 1} al {fin}."
        elif max(im.size) > MAX_LADO * 1.3:
            info += " Se muestra reducida; si no distingues un detalle, vuelve a leerla con «zona»."
        return Lectura(info, tuple(a_jpeg(im, c) for c in trozos[desde:fin]), fin if fin < len(trozos) else None, True)


# ---------------------------------------------------------------- PDF

def _texto_dudoso(texto: str) -> bool:
    """Poco texto, letras sueltas («J A V I E R») o símbolos sin traducir: hay que ver la página."""
    if len(texto.strip()) < 40:
        return True
    palabras = re.findall(r"\w+", texto)
    sueltas = sum(1 for p in palabras if len(p) == 1 and p.isalpha() and p.lower() not in "aeiouy")
    raros = sum(1 for c in texto if c in "\ufffd\uffff" or 0xE000 <= ord(c) <= 0xF8FF)
    return sueltas > len(palabras) * 0.08 or raros > max(3, len(texto) * 0.01)


def _pdf(datos: bytes, desde: int, vista: bool, zona: str) -> Lectura:
    import pypdfium2

    with _pdfium:
        try:
            doc = pypdfium2.PdfDocument(datos)
        except pypdfium2.PdfiumError as exc:
            if "password" in str(exc).lower():
                raise NoLegible("El PDF está protegido con contraseña. Guárdalo sin contraseña y vuelve a subirlo.") from exc
            raise NoLegible("El PDF está dañado y no se puede abrir.") from exc
        try:
            total = len(doc)
            if desde >= total:
                raise NoLegible(f"El PDF solo tiene {total} páginas.")
            try:
                doc.init_forms()  # los campos rellenados de un formulario también se ven
            except Exception:
                pass
            ver_todas = vista or bool(zona) or total <= PDF_CORTO
            partes, imagenes, largo, i = [], [], 0, desde
            while i < total and len(imagenes) < IMAGENES_POR_LECTURA and largo < TEXTO_POR_TRAMO:
                pagina = doc[i]
                zona_texto = pagina.get_textpage()
                texto = zona_texto.get_text_bounded().replace("\r\n", "\n").replace("\ufffe", "-").strip()
                dudoso = _texto_dudoso(texto)
                nota = ""
                if ver_todas or (dudoso and next(pagina.get_objects(max_depth=3), None) is not None):
                    ancho, alto = pagina.get_size()
                    escala = min(MAX_LADO / max(ancho, alto), 6)
                    if zona:
                        x1, y1, x2, y2 = _caja(zona, 10_000, 10_000)
                        escala = min(escala * 10_000 / max(x2 - x1, y2 - y1), 8)
                    imagen = pagina.render(scale=escala, may_draw_forms=True).to_pil()
                    imagenes.append(a_jpeg(imagen, _caja(zona, *imagen.size)))
                    nota = f" (imagen {len(imagenes)})"
                    if dudoso:
                        nota += " · el texto extraído no es fiable: guíate por la imagen"
                partes.append(f"--- página {i + 1}{nota} ---\n{texto}")
                largo += len(texto)
                i += 1
                if zona:
                    break
        finally:
            doc.close()
    cabecera = f"PDF de {total} páginas. Aquí, de la {desde + 1} a la {i}."
    if not ver_todas:
        cabecera += " Para ver una página tal cual (tablas, gráficos, firmas), usa vista=true con desde=página-1."
    return Lectura(cabecera + "\n" + "\n".join(partes), tuple(imagenes), i if i < total else None, True)


# ---------------------------------------------------------------- Office moderno

def _docx(datos: bytes) -> str:
    # Texto borrado con control de cambios, códigos de campo y copias para versiones antiguas.
    OMITIR = {"del", "moveFrom", "instrText", "Fallback", "pPr", "rPr", "tblPr", "sectPr", "delText"}

    with _abrir_zip(datos) as z:
        nombres = set(z.namelist())

        def leer(parte: str) -> str:
            rel = _relaciones(z, parte)

            def dentro(e) -> str:
                nombre = _local(e)
                if nombre in OMITIR:
                    return ""
                if nombre == "t":
                    return e.text or ""
                if nombre in ("tab", "ptab"):
                    return "\t"
                if nombre in ("br", "cr"):
                    return "\n"
                if nombre == "noBreakHyphen":
                    return "-"
                if nombre == "sym":
                    return "•"
                if nombre == "tbl":
                    return bloques([e]) + "\n"
                if nombre == "txbxContent":
                    return "\n[cuadro de texto] " + bloques(e) + "\n"
                if nombre == "blip":
                    destino = rel.get(_attr(e, "embed") or "", "")
                    return f"[imagen: {destino}]" if destino in nombres else ""
                if nombre == "chart" and (destino := rel.get(_attr(e, "id") or "")) in nombres:
                    return "\n" + _grafico(z.read(destino)) + "\n"
                if nombre in ("footnoteReference", "endnoteReference", "commentReference"):
                    return f"[{ {'f': 'nota', 'e': 'nota final', 'c': 'comentario'}[nombre[0]] } {_attr(e, 'id')}]"
                texto = "".join(map(dentro, e))
                if nombre == "hyperlink":
                    url = rel.get(_attr(e, "id") or "", "")
                    if url.startswith(("http", "mailto:")) and url.removeprefix("mailto:") not in texto:
                        texto += f" ({url})"
                return texto

            def parrafo(p) -> str:
                texto = dentro(p).strip("\n")
                props = next((h for h in p if _local(h) == "pPr"), None)
                if props is None or not texto.strip():
                    return texto
                estilo = next((_attr(h, "val") or "" for h in props if _local(h) == "pStyle"), "")
                nivel = re.search(r"(?i)(?:heading|t[ií]tulo|ttulo)\s*(\d)", estilo)
                if nivel:
                    return "#" * int(nivel.group(1)) + " " + texto
                if any(_local(h) == "numPr" for h in props):
                    sangria = next((int(_attr(h, "val") or 0) for h in props.iter() if _local(h) == "ilvl"), 0)
                    return "  " * sangria + "• " + texto
                return texto

            def bloques(padre) -> str:
                salida = []
                for e in padre:
                    nombre = _local(e)
                    if nombre == "p":
                        salida.append(parrafo(e))
                    elif nombre == "tbl":
                        filas = [
                            [bloques([c]).strip() for c in celdas(f)]
                            for f in e.iter() if _local(f) == "tr" and f in propias(e)
                        ]
                        salida.append(_tabla(filas))
                    elif nombre in ("tc", "sdt", "sdtContent", "ins", "moveTo", "customXml", "footnote", "endnote", "comment", "body", "hdr", "ftr"):
                        texto = bloques(e)
                        if nombre in ("footnote", "endnote", "comment"):
                            if not texto.strip():
                                continue
                            texto = f"[{_attr(e, 'id')}] {(_attr(e, 'author') or '') + ': ' if nombre == 'comment' else ''}{texto.strip()}"
                        salida.append(texto)
                return "\n".join(salida)

            def propias(tabla) -> list:
                """Filas de esta tabla, sin las de tablas anidadas."""
                filas, pila = [], list(tabla)
                while pila:
                    h = pila.pop(0)
                    if _local(h) == "tr":
                        filas.append(h)
                    elif _local(h) != "tbl":
                        pila = list(h) + pila
                return filas

            def celdas(fila) -> list:
                salida, pila = [], list(fila)
                while pila:
                    h = pila.pop(0)
                    if _local(h) == "tc":
                        salida.append(h)
                    elif _local(h) in ("sdt", "sdtContent", "ins"):
                        pila = list(h) + pila
                return salida

            return re.sub(r"\n{3,}", "\n\n", bloques(ET.fromstring(z.read(parte)))).strip()

        principal = next((n for n in ("word/document.xml", "word/document2.xml") if n in nombres), None)
        if principal is None:
            raise NoLegible("El documento de Word está dañado: no contiene texto principal.")
        partes = [leer(principal)]
        titulos = (("header", "encabezado"), ("footer", "pie de página"), ("footnotes", "notas al pie"),
                   ("endnotes", "notas finales"), ("comments", "comentarios"))
        for prefijo, titulo in titulos:
            vistos = []
            for n in sorted(n for n in nombres if re.fullmatch(rf"word/{prefijo}\d*\.xml", n)):
                texto = leer(n)
                if texto and texto not in vistos:
                    vistos.append(texto)
            if vistos:
                partes.append(f"[{titulo}]\n" + "\n".join(vistos))
    return "\n\n".join(partes)


def _pptx(datos: bytes) -> str:
    with _abrir_zip(datos) as z:
        nombres = set(z.namelist())
        rel = _relaciones(z, "ppt/presentation.xml")
        orden = [rel.get(_attr_rel(e), "") for e in ET.fromstring(z.read("ppt/presentation.xml")).iter() if _local(e) == "sldId"]

        def texto(e) -> str:
            nombre = _local(e)
            if nombre == "t":
                return e.text or ""
            if nombre == "br":
                return "\n"
            return "".join(map(texto, e))

        def contenido(raiz, rels) -> list[str]:
            salida = []
            for e in raiz:
                nombre = _local(e)
                if nombre == "tbl":
                    salida.append(_tabla([[texto(c).strip() for c in f if _local(c) == "tc"] for f in e if _local(f) == "tr"]))
                elif nombre == "p":
                    salida.append(texto(e))
                elif nombre == "blip":
                    destino = rels.get(_attr(e, "embed") or "", "")
                    if destino in nombres:
                        salida.append(f"[imagen: {destino}]")
                elif nombre == "chart" and rels.get(_attr(e, "id") or "") in nombres:
                    salida.append(_grafico(z.read(rels[_attr(e, "id")])))
                elif nombre == "relIds":  # SmartArt
                    destino = rels.get(_attr(e, "dm") or "")
                    if destino in nombres:
                        salida += contenido(ET.fromstring(z.read(destino)), {})
                elif nombre != "Fallback":
                    salida += contenido(e, rels)
            return [s for s in salida if s.strip()]

        salida = []
        for i, parte in enumerate((p for p in orden if p in nombres), 1):
            rels = _relaciones(z, parte)
            raiz = ET.fromstring(z.read(parte))
            oculta = " (oculta)" if raiz.get("show") == "0" else ""
            salida.append(f"--- diapositiva {i}{oculta} ---\n" + "\n".join(contenido(raiz, rels)))
            notas = next((d for d in rels.values() if "/notesSlides/" in d and d in nombres), None)
            if notas:
                lineas = [t for t in contenido(ET.fromstring(z.read(notas)), {}) if not t.strip().isdigit()]
                if lineas:
                    salida.append("[notas del orador]\n" + "\n".join(lineas))
    return "Para ver el diseño de las diapositivas, usa vista=true.\n" + "\n".join(salida)


def _attr_rel(e: ET.Element) -> str:
    """r:id de una diapositiva (tiene también un «id» propio sin espacio de nombres)."""
    return next((v for k, v in e.attrib.items() if k.endswith("}id")), "")


def _celda(v, formato: str = "") -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "VERDADERO" if v else "FALSO"
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d" if v.time() == time(0) else "%Y-%m-%d %H:%M:%S")
    if isinstance(v, (date, time, timedelta)):
        return str(v)
    if isinstance(v, (int, float)):
        if "%" in formato:
            return f"{v * 100:.10g}%"
        return str(v) if isinstance(v, int) else f"{v:.15g}"  # como Excel: 0,1+0,2 es 0,3
    v = getattr(v, "text", v)  # fórmulas matriciales
    return str(v).replace("\t", " ").replace("\r", "").replace("\n", " / ")


def _hoja(nombre: str, filas, extra: str = "") -> str:
    """Filas numeradas y columnas con letra, para poder citar celdas."""
    from openpyxl.utils import get_column_letter

    cuerpo, ancho, total = [], 0, 0
    for n, fila in filas:
        while fila and not fila[-1]:
            fila.pop()
        if not fila:
            continue
        ancho = max(ancho, len(fila))
        cuerpo.append(f"{n}\t" + "\t".join(fila))
        total += len(cuerpo[-1])
        if total > MAX_EXTRAIDO:
            cuerpo.append("[hoja demasiado grande: aquí se corta]")
            break
    if not cuerpo:
        return f"--- hoja «{nombre}»{extra} ---\n(sin datos)"
    letras = "\t".join(get_column_letter(i + 1) for i in range(ancho))
    return f"--- hoja «{nombre}»{extra} ---\n\t{letras}\n" + "\n".join(cuerpo)


def _xlsx(datos: bytes) -> str:
    from openpyxl import load_workbook

    with _abrir_zip(datos) as z:
        nombres = z.namelist()
        graficos = [_grafico(z.read(n)) for n in nombres if re.fullmatch(r"xl/charts/chart\d+\.xml", n)]
        imagenes = [n for n in nombres if n.startswith("xl/media/")]
    # El valor que guardó Excel; si no lo guardó, la fórmula. Las fórmulas se listan aparte.
    valores = load_workbook(io.BytesIO(datos), data_only=True)
    originales = load_workbook(io.BytesIO(datos))
    partes = []
    for hoja in valores.worksheets:
        formulas, comentarios, sin_valor = [], [], 0
        original = originales[hoja.title]
        filas = []
        for n, (fila, fila_o) in enumerate(zip(hoja.iter_rows(), original.iter_rows()), 1):
            linea = []
            for c, o in zip(fila, fila_o):
                if o.data_type == "f":
                    formulas.append(f"{o.coordinate}: {_celda(o.value)}")
                    sin_valor += c.value is None
                if o.comment:
                    comentarios.append(f"{o.coordinate}: {o.comment.text.strip()}")
                linea.append(_celda(c.value if c.value is not None else o.value, c.number_format or ""))
            filas.append((n, linea))
        texto = _hoja(hoja.title, filas, " (oculta)" if hoja.sheet_state != "visible" else "")
        if hoja.merged_cells.ranges:
            rangos = [str(r) for r in hoja.merged_cells.ranges]
            texto += "\n[celdas combinadas] " + ", ".join(rangos[:60]) + (" …" if len(rangos) > 60 else "")
        if formulas:
            texto += f"\n[fórmulas: {len(formulas)}] " + "; ".join(formulas[:60]) + (" …" if len(formulas) > 60 else "")
        if sin_valor:
            texto += f"\n[aviso] {sin_valor} fórmulas no tienen resultado guardado: se muestra la fórmula, no el valor."
        if comentarios:
            texto += "\n[comentarios] " + "; ".join(comentarios[:100])
        partes.append(texto)
    partes += graficos
    if imagenes:
        partes.append("\n".join(f"[imagen: {n}]" for n in imagenes))
    return "\n\n".join(partes)


def _xls(datos: bytes) -> str:
    import xlrd

    libro = xlrd.open_workbook(file_contents=datos, formatting_info=True)

    def valor(c):
        if c.ctype == xlrd.XL_CELL_DATE:
            try:
                return _celda(xlrd.xldate_as_datetime(c.value, libro.datemode))
            except (ValueError, OverflowError):
                pass
        if c.ctype == xlrd.XL_CELL_BOOLEAN:
            return _celda(bool(c.value))
        if c.ctype == xlrd.XL_CELL_ERROR:
            return xlrd.error_text_from_code.get(c.value, "#ERROR")
        formato = libro.format_map.get(libro.xf_list[c.xf_index].format_key) if c.xf_index is not None else None
        return _celda(c.value or (None if c.value == "" else c.value), formato.format_str if formato else "")

    return "\n\n".join(
        _hoja(h.name, ((i + 1, [valor(c) for c in h.row(i)]) for i in range(h.nrows)), " (oculta)" if h.visibility else "")
        for h in libro.sheets()
    )


# ---------------------------------------------------------------- otros documentos

def _odf(datos: bytes) -> str:
    with _abrir_zip(datos) as z:
        raiz = ET.fromstring(z.read("content.xml"))

    def en_linea(e) -> str:
        nombre = _local(e)
        if nombre in ("tracked-changes", "annotation-end"):
            return ""
        propio = {"tab": "\t", "line-break": "\n", "s": " " * int(_attr(e, "c") or 1)}.get(nombre, "") if nombre in ("tab", "line-break", "s") else ""
        return propio + (e.text or "") + "".join(en_linea(h) + (h.tail or "") for h in e)

    def bloques(padre) -> list[str]:
        salida = []
        for e in padre:
            nombre = _local(e)
            if nombre in ("p", "h"):
                salida.append(en_linea(e))
            elif nombre == "table":
                filas = []
                for f in (x for x in e.iter() if _local(x) == "table-row"):
                    fila = []
                    for c in f:
                        if _local(c) in ("table-cell", "covered-table-cell"):
                            texto = " / ".join(bloques(c))
                            fila += [texto] * min(int(_attr(c, "number-columns-repeated") or 1), 200)
                    while fila and not fila[-1]:
                        fila.pop()
                    if fila:
                        filas += [fila] * min(int(_attr(f, "number-rows-repeated") or 1), 1000)
                salida.append(f"--- {_attr(e, 'name') or 'tabla'} ---\n" + _tabla(filas))
            elif nombre == "page":
                salida.append(f"--- diapositiva {_attr(e, 'name') or ''} ---")
                salida += bloques(e)
            elif nombre != "tracked-changes":
                salida += bloques(e)
        return salida

    return "\n".join(bloques(raiz)).strip()


def _html(texto: str) -> str:
    texto = re.sub(r"(?is)<!--.*?-->|<(script|style|head)\b.*?</\1>", "", texto)
    texto = re.sub(r"[ \t\r\n]+", " ", texto)
    texto = re.sub(r'(?i)<a\b[^>]*href="(https?:[^"]+)"[^>]*>(.*?)</a>', r"\2 (\1)", texto)
    texto = re.sub(r"(?i)</t[dh]>", " | ", texto)
    texto = re.sub(r"(?i)<li\b[^>]*>", "\n• ", texto)
    texto = re.sub(r"(?i)<br[^>]*>|</?(p|div|ul|ol|tr|table|h[1-6]|blockquote|section|article)\b[^>]*>", "\n", texto)
    texto = unescape(re.sub(r"<[^>]+>", "", texto))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(li.strip() for li in texto.split("\n"))).strip()


def _epub(datos: bytes) -> str:
    with _abrir_zip(datos) as z:
        nombres = z.namelist()
        opf = next((n for n in nombres if n.endswith(".opf")), None)
        paginas = []
        if opf:  # orden de lectura del libro
            raiz = ET.fromstring(z.read(opf))
            rutas = {e.get("id"): e.get("href", "") for e in raiz.iter() if _local(e) == "item"}
            base = str(PurePosixPath(opf).parent)
            paginas = [os.path.normpath(f"{base}/{rutas.get(e.get('idref'), '')}").replace("\\", "/") for e in raiz.iter() if _local(e) == "itemref"]
        paginas = [p for p in paginas if p in nombres] or [n for n in nombres if n.lower().endswith((".xhtml", ".html", ".htm"))]
        return "\n\n".join(_html(z.read(n).decode("utf-8", errors="replace")) for n in paginas)


def _rtf(datos: bytes) -> str:
    from striprtf.striprtf import rtf_to_text

    return rtf_to_text(datos.decode("cp1252", errors="replace"), errors="ignore")


def _ipynb(datos: bytes) -> str:
    salida, imagenes = [], 0
    for i, c in enumerate(json.loads(datos.decode("utf-8-sig")).get("cells", []), 1):
        salida.append(f"--- celda {i} ({'código' if c.get('cell_type') == 'code' else 'texto'}) ---\n{''.join(c.get('source', []))}")
        for o in c.get("outputs", []):
            tipos = o.get("data", {})
            imagenes += any(t.startswith("image/") for t in tipos)
            texto = o.get("text") or tipos.get("text/plain") or ([f"{o['ename']}: {o.get('evalue', '')}"] if "ename" in o else [])
            if texto:
                salida.append(f"[salida]\n{''.join(texto)}")
    if imagenes:
        salida.append(f"[aviso] El cuaderno contiene {imagenes} gráficos o imágenes que aquí no se muestran.")
    return "\n".join(salida)


def _correo(datos: bytes):
    from email import message_from_bytes, policy

    return message_from_bytes(datos, policy=policy.default)


def _adjuntos_eml(datos: bytes) -> dict[str, Callable[[], bytes]]:
    return {
        a.get_filename() or f"adjunto {i}": lambda a=a: a.get_payload(decode=True) or a.as_bytes()
        for i, a in enumerate(_correo(datos).iter_attachments(), 1)
    }


def _eml(datos: bytes) -> str:
    m = _correo(datos)
    cabeceras = "\n".join(f"{k}: {m[k]}" for k in ("From", "To", "Cc", "Date", "Subject") if m[k])
    cuerpo = m.get_body(preferencelist=("plain", "html"))
    texto = cuerpo.get_content() if cuerpo else ""
    if cuerpo and cuerpo.get_content_type() == "text/html":
        texto = _html(texto)
    return f"{cabeceras}\n\n{texto}" + _lista_adjuntos(_adjuntos_eml(datos))


def _lista_adjuntos(nombres) -> str:
    return "\n\nAdjuntos del correo (léelos con «dentro»):\n" + "\n".join(f"- {n}" for n in nombres) if nombres else ""


@contextmanager
def _ole(datos: bytes):
    import olefile

    with olefile.OleFileIO(io.BytesIO(datos)) as o:
        yield o


def _campo_msg(o, base: str, clave: str) -> str:
    for tipo, cod in (("001F", "utf-16-le"), ("001E", "cp1252")):
        ruta = f"{base}__substg1.0_{clave}{tipo}"
        if o.exists(ruta):
            return o.openstream(ruta).read().decode(cod, errors="replace").strip("\x00")
    return ""


def _adjuntos_msg(datos: bytes) -> dict[str, Callable[[], bytes]]:
    salida = {}
    with _ole(datos) as o:
        for base in sorted({d[0] for d in o.listdir() if d[0].startswith("__attach")}):
            contenido = f"{base}/__substg1.0_37010102"
            if o.exists(contenido):
                nombre = _campo_msg(o, base + "/", "3707") or _campo_msg(o, base + "/", "3704") or base
                salida[nombre] = lambda b=o.openstream(contenido).read(): b
    return salida


def _msg(datos: bytes) -> str:
    with _ole(datos) as o:
        campos = {"De": "0C1A", "Correo": "5D01", "Para": "0E04", "Cc": "0E03", "Asunto": "0037"}
        cabeceras = "\n".join(f"{n}: {v}" for n, c in campos.items() if (v := _campo_msg(o, "", c)))
        cuerpo = _campo_msg(o, "", "1000")
        if not cuerpo and o.exists("__substg1.0_10130102"):
            cuerpo = _html(decodificar(o.openstream("__substg1.0_10130102").read()) or "")
    return f"{cabeceras}\n\n{cuerpo or '[aviso] No se pudo extraer el cuerpo del mensaje.'}" + _lista_adjuntos(_adjuntos_msg(datos))


def _sqlite(datos: bytes) -> str:
    with tempfile.TemporaryDirectory() as d:
        ruta = Path(d) / "base.db"
        ruta.write_bytes(datos)
        con = sqlite3.connect(f"{ruta.as_uri()}?mode=ro&immutable=1", uri=True)
        try:
            partes = []
            for (tabla,) in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall():
                q = '"' + tabla.replace('"', '""') + '"'
                total = con.execute(f"SELECT count(*) FROM {q}").fetchone()[0]
                cur = con.execute(f"SELECT * FROM {q} LIMIT 200")
                filas = [[c[0] for c in cur.description]] + [["(binario)" if isinstance(v, bytes) else _celda(v) for v in f] for f in cur]
                partes.append(f"--- tabla «{tabla}»: {total} filas{', se muestran 200' if total > 200 else ''} ---\n" + _tabla(filas))
            return "Base de datos SQLite.\n" + "\n\n".join(partes)
        finally:
            con.close()


# ---------------------------------------------------------------- Office antiguo y vista de página

# Se abre en una instancia oculta, de solo lectura, con las macros prohibidas y una
# contraseña falsa para que un archivo protegido dé error en vez de abrir una ventana.
_PS_OFFICE = r"""
$ErrorActionPreference='Stop'; $e=$env:BAKI_ENTRADA; $s=$env:BAKI_SALIDA
switch ($env:BAKI_APP) {
 'word' {
  $a=New-Object -ComObject Word.Application
  try { $a.Visible=$false; $a.DisplayAlerts=0; $a.AutomationSecurity=3
   $d=$a.Documents.Open($e,$false,$true,$false,'baki-sin-clave')
   if ($env:BAKI_PDF) { $d.ExportAsFixedFormat($s,17) } else { $d.SaveAs2($s,16) }
   $d.Close([ref]0) } finally { $a.Quit([ref]0) } }
 'excel' {
  $a=New-Object -ComObject Excel.Application
  try { $a.Visible=$false; $a.DisplayAlerts=$false; $a.AutomationSecurity=3; $a.AskToUpdateLinks=$false
   $d=$a.Workbooks.Open($e,0,$true,5,'baki-sin-clave'); $d.SaveAs($s,51); $d.Close($false) } finally { $a.Quit() } }
 'powerpoint' {
  $a=New-Object -ComObject PowerPoint.Application
  try { $a.AutomationSecurity=3; $a.DisplayAlerts=1
   $d=$a.Presentations.Open($e,-1,0,0); $f=24; if ($env:BAKI_PDF) { $f=32 }; $d.SaveAs($s,$f); $d.Close()
  } finally { if ($a.Presentations.Count -eq 0) { $a.Quit() } } }
}
"""


def _con_office(datos: bytes, sufijo: str, app: str, pdf: bool = False) -> bytes:
    """Convierte con el Office instalado: a su formato moderno o a PDF."""
    salida = ".pdf" if pdf else {"word": ".docx", "excel": ".xlsx", "powerpoint": ".pptx"}[app]
    with _office, tempfile.TemporaryDirectory(prefix="baki_", ignore_cleanup_errors=True) as d:
        entrada, destino = Path(d) / f"entrada{sufijo}", Path(d) / f"salida{salida}"
        entrada.write_bytes(datos)
        entorno = {**os.environ, "BAKI_ENTRADA": str(entrada), "BAKI_SALIDA": str(destino), "BAKI_APP": app}
        entorno.pop("BAKI_PDF", None)
        if pdf:
            entorno["BAKI_PDF"] = "1"
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", _PS_OFFICE], env=entorno, timeout=90,
                capture_output=True, stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.TimeoutExpired):
            r = None
        if r is None or r.returncode or not destino.is_file():
            raise NoLegible(f"No se pudo abrir con {app.capitalize()}: está protegido, dañado o el programa no responde.")
        return destino.read_bytes()


ANTIGUOS = {
    ".doc": "word", ".dot": "word", ".wps": "word", ".ppt": "powerpoint", ".pps": "powerpoint", ".pot": "powerpoint", ".xlsb": "excel",
}
CON_VISTA = {
    ".docx": "word", ".docm": "word", ".doc": "word", ".rtf": "word", ".odt": "word",
    ".pptx": "powerpoint", ".pptm": "powerpoint", ".ppsx": "powerpoint", ".ppt": "powerpoint", ".pps": "powerpoint", ".odp": "powerpoint",
}


# ---------------------------------------------------------------- comprimidos

@contextmanager
def _descomprimido(datos: bytes, nombre: str):
    """RAR, 7z, TAR… con el tar.exe de Windows, en una carpeta temporal que se borra al terminar."""
    tar = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "tar.exe"
    comun = {"capture_output": True, "stdin": subprocess.DEVNULL, "timeout": 90,
             "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    with tempfile.TemporaryDirectory(prefix="baki_", ignore_cleanup_errors=True) as d:
        archivo, destino = Path(d) / "archivo", Path(d) / "dentro"
        archivo.write_bytes(datos)
        destino.mkdir()
        try:
            lista = subprocess.run([str(tar), "-tvf", str(archivo)], **comun)
            tamanos = re.findall(rb"(?m)^\S+\s+\d+\s+\S+\s+\S+\s+(\d+)\s", lista.stdout)
            if lista.returncode or sum(map(int, tamanos)) > MAX_DESCOMPRIMIDO:
                raise NoLegible(f"No se pudo abrir «{Path(nombre).name}»: tiene contraseña, está dañado o es demasiado grande.")
            if subprocess.run([str(tar), "-xf", str(archivo), "-C", str(destino)], **comun).returncode:
                raise NoLegible(f"No se pudo descomprimir «{Path(nombre).name}»: tiene contraseña o está dañado.")
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise NoLegible("No se pudo descomprimir el archivo.") from exc
        yield {
            f.relative_to(destino).as_posix(): f for f in sorted(destino.rglob("*")) if f.is_file() and not f.is_symlink()
        }


def _lista(archivos: list[tuple[str, int]]) -> str:
    lineas = [f"- {n} ({t} bytes)" for n, t in archivos[:1000]]
    if len(archivos) > 1000:
        lineas.append(f"… y {len(archivos) - 1000} más")
    return (
        f"Archivo comprimido con {len(archivos)} archivos. Para leer uno, llama a leer_archivo con la misma ruta "
        "y «dentro» con el nombre exacto:\n" + "\n".join(lineas)
    )


def _lista_zip(datos: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(datos)) as z:
        return _lista([(i.filename, i.file_size) for i in z.infolist() if not i.is_dir()])


COMPRIMIDOS = {".rar", ".7z", ".tar", ".tgz", ".tbz2", ".txz", ".cab"}
FIRMAS_COMPRIMIDO = (b"Rar!\x1a\x07", b"7z\xbc\xaf\x27\x1c")


def _es_comprimido(datos: bytes, sufijo: str) -> bool:
    return sufijo in COMPRIMIDOS or datos.startswith(FIRMAS_COMPRIMIDO)


def _sin_gzip(datos: bytes) -> bytes:
    import gzip

    with gzip.open(io.BytesIO(datos)) as g:
        plano = g.read(MAX_BYTES + 1)
    if len(plano) > MAX_BYTES:
        raise NoLegible("El archivo ocupa demasiado al descomprimirlo; no se abre por seguridad.")
    return plano


def _de_dentro(datos: bytes, nombre: str, dentro: str) -> bytes:
    """Saca un archivo contenido en otro: comprimidos, documentos de Office y correos."""
    sufijo = Path(nombre).suffix.lower()
    if sufijo in (".eml", ".msg"):
        adjuntos = _adjuntos_eml(datos) if sufijo == ".eml" else _adjuntos_msg(datos)
        if dentro in adjuntos:
            return adjuntos[dentro]()
    elif datos.startswith(b"PK"):
        with _abrir_zip(datos) as z:
            info = next((i for i in z.infolist() if i.filename == dentro), None)
            if info:
                if info.flag_bits & 1:
                    raise NoLegible("El archivo comprimido tiene contraseña.")
                return z.read(info)
    elif _es_comprimido(datos, sufijo) or datos.startswith(b"\x1f\x8b") and _sin_gzip(datos)[257:262] == b"ustar":
        with _descomprimido(datos, nombre) as archivos:
            if dentro in archivos:
                return archivos[dentro].read_bytes()
    raise NoLegible(f"No hay ningún «{dentro}» dentro del archivo.")


# ---------------------------------------------------------------- entrada

FORMATOS = {
    **dict.fromkeys((".docx", ".docm", ".dotx", ".dotm"), _docx),
    **dict.fromkeys((".pptx", ".pptm", ".ppsx", ".ppsm", ".potx"), _pptx),
    **dict.fromkeys((".xlsx", ".xlsm", ".xltx", ".xltm"), _xlsx),
    **dict.fromkeys((".odt", ".ods", ".odp", ".ott"), _odf),
    ".xls": _xls, ".epub": _epub, ".rtf": _rtf, ".eml": _eml, ".mht": _eml, ".mhtml": _eml, ".msg": _msg,
    ".ipynb": _ipynb, ".zip": _lista_zip,
}


def _tipo_real(datos: bytes, sufijo: str) -> str:
    """Corrige la extensión cuando el contenido dice otra cosa (un .xls que es .xlsx, un .doc que es RTF…)."""
    if datos.startswith(b"%PDF-"):
        return ".pdf"
    if datos.startswith(b"{\\rtf"):
        return ".rtf"
    if datos.startswith((b"\x89PNG", b"\xff\xd8\xff", b"GIF8", b"II*\x00", b"MM\x00*")) or datos[:4] == b"RIFF" and datos[8:12] == b"WEBP":
        return sufijo if sufijo in IMAGENES else ".png"
    if datos.startswith(b"PK\x03\x04") and sufijo not in FORMATOS or datos.startswith(b"PK\x03\x04") and sufijo in (".xls", ".rtf", ".msg"):
        with zipfile.ZipFile(io.BytesIO(datos)) as z:
            nombres = z.namelist()
        for carpeta, tipo in (("word/", ".docx"), ("ppt/", ".pptx")):
            if any(n.startswith(carpeta) for n in nombres):
                return tipo
        if "xl/workbook.xml" in nombres:
            return ".xlsx"
        return sufijo if sufijo == ".xlsb" else ".zip"
    return sufijo


def _extraer(datos: bytes, nombre: str, desde: int, vista: bool, zona: str) -> Lectura:
    if not datos:
        return Lectura("(El archivo está vacío.)")
    sufijo = _tipo_real(datos, Path(nombre).suffix.lower())
    ole = datos.startswith(b"\xd0\xcf\x11\xe0")
    if ole:
        with _ole(datos) as o:
            if o.exists("EncryptedPackage"):
                raise NoLegible("El documento está protegido con contraseña. Guárdalo sin contraseña y vuelve a subirlo.")
            if sufijo in FORMATOS and sufijo not in (".xls", ".msg"):
                sufijo = next((s for flujo, s in (("WordDocument", ".doc"), ("PowerPoint Document", ".ppt"), ("Workbook", ".xls")) if o.exists(flujo)), sufijo)
    if sufijo in IMAGENES:
        return _imagen(datos, desde, zona)
    if sufijo == ".pdf":
        return _pdf(datos, desde, vista, zona)
    if (vista or zona) and sufijo in CON_VISTA:
        return _pdf(_vista_office(datos, sufijo), desde, True, zona)
    if sufijo in ANTIGUOS and (ole or sufijo == ".xlsb"):
        app = ANTIGUOS[sufijo]
        moderno = _con_office(datos, sufijo, app)
        return Lectura({"word": _docx, "excel": _xlsx, "powerpoint": _pptx}[app](moderno))
    if sufijo in FORMATOS:
        return Lectura(FORMATOS[sufijo](datos))
    if sufijo in (".pages", ".numbers") or datos.startswith(b"PK\x03\x04"):
        with _abrir_zip(datos) as z:
            previa = next((n for n in z.namelist() if n.lower() in ("preview.jpg", "quicklook/preview.pdf")), None)
            if previa and sufijo in (".pages", ".numbers"):
                r = _extraer(z.read(previa), previa, desde, vista, zona)
                return r._replace(texto="[aviso] Documento de Apple: solo se ve la vista previa, normalmente la primera página. "
                                        "Para leerlo entero, expórtalo a PDF.\n" + r.texto)
        return Lectura(_lista_zip(datos))
    if datos.startswith(b"SQLite format 3\x00"):
        return Lectura(_sqlite(datos))
    if _es_comprimido(datos, sufijo):
        with _descomprimido(datos, nombre) as archivos:
            return Lectura(_lista([(n, f.stat().st_size) for n, f in archivos.items()]))
    if datos.startswith(b"\x1f\x8b"):
        plano = _sin_gzip(datos)
        if plano[257:262] == b"ustar":
            return _extraer(plano, "archivo.tar", desde, vista, zona)
        return _extraer(plano, Path(nombre).stem, desde, vista, zona)
    texto = decodificar(datos)
    if texto is None:
        raise NoLegible(f"No se puede leer: el formato {sufijo or 'de este archivo'} no es compatible.")
    return Lectura(texto)


@lru_cache(maxsize=2)
def _vista_office(datos: bytes, sufijo: str) -> bytes:
    return _con_office(datos, sufijo, CON_VISTA[sufijo], pdf=True)


@lru_cache(maxsize=4)
def _cache(ruta: str, _mtime: int, _tam: int, dentro: str, desde: int, vista: bool, zona: str) -> Lectura:
    datos, nombre = Path(ruta).read_bytes(), ruta
    if dentro:
        datos, nombre = _de_dentro(datos, nombre, dentro), dentro
        if len(datos) > MAX_BYTES:
            raise NoLegible("Ese archivo es demasiado grande para leerlo.")
    return _extraer(datos, nombre, desde, vista, zona)


def leer(ruta: Path, desde: int = 0, dentro: str = "", maximo: int = 40_000, vista: bool = False, zona: str = "") -> dict:
    """Devuelve texto e imágenes, y desde dónde seguir si queda contenido."""
    st = ruta.stat()
    if st.st_size > MAX_BYTES:
        raise NoLegible(f"Pesa {st.st_size // 1_000_000} MB; solo se pueden leer archivos de hasta {MAX_BYTES // 1_000_000} MB.")
    desde = max(0, desde)
    clave = (str(ruta), st.st_mtime_ns, st.st_size, dentro)
    try:
        r = _cache(*clave, 0, vista, zona) if not zona or not desde else None
        if desde and (r is None or r.por_paginas):
            r = _cache(*clave, desde, vista, zona)
    except NoLegible:
        raise
    except Exception as exc:
        raise NoLegible(f"No se pudo leer: el archivo parece dañado, protegido o de otro formato ({type(exc).__name__}).") from exc
    if r.por_paginas:
        return {"texto": r.texto, "imagenes": list(r.imagenes), "siguiente": r.siguiente}
    fin = desde + maximo
    return {"texto": r.texto[desde:fin], "imagenes": list(r.imagenes), "siguiente": fin if fin < len(r.texto) else None}


def bloque_imagen(jpeg: bytes) -> dict:
    return {"type": "image", "data": base64.b64encode(jpeg).decode("ascii"), "mimeType": "image/jpeg"}

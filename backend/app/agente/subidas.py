"""Archivos que el usuario sube desde el chat.

Se guardan en Documentos\\BAKI\\Subidos\\<año-mes>, fuera del repositorio, y a
BAKI se le pasa la ruta: los lee con leer_archivo y los puede mover o copiar.
"""

import os
import re
from datetime import datetime
from pathlib import Path

from app.agente import config as cfg

CARPETA = cfg.HOME / "Documents" / "BAKI" / "Subidos"
MAX_SUBIDA = 500_000_000
MAX_ADJUNTOS = 20
MARCA = "[Archivos adjuntos]"
SIN_TEXTO = "Te adjunto esto. Léelo y dime qué es y lo más importante."
RESERVADOS = {"con", "prn", "aux", "nul", *(f"{p}{i}" for p in ("com", "lpt") for i in range(1, 10))}


def nombre_seguro(nombre: str) -> str:
    base = re.split(r"[\\/]", str(nombre or ""))[-1]
    base = re.sub(r'[<>:"|?*\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069]', "_", base).lstrip().rstrip(" .")
    tallo, sufijo = os.path.splitext(base)
    if tallo.split(".")[0].strip().lower() in RESERVADOS:
        tallo = "_" + tallo
    return (tallo[:110].rstrip(" .") + sufijo[:20]) or "archivo"


def reservar(nombre: str) -> tuple[Path, Path]:
    """Ruta final libre y su temporal, ya creado para que nadie más use el nombre."""
    carpeta = CARPETA / f"{datetime.now():%Y-%m}"
    carpeta.mkdir(parents=True, exist_ok=True)
    limpio = nombre_seguro(nombre)
    tallo, sufijo = os.path.splitext(limpio)
    for i in range(1, 10_000):
        final = carpeta / (limpio if i == 1 else f"{tallo} ({i}){sufijo}")
        temporal = final.with_name(final.name + ".subiendo")
        if final.exists():
            continue
        try:
            temporal.touch(exist_ok=False)
        except FileExistsError:
            continue
        return final, temporal
    raise OSError("No se pudo reservar un nombre para el archivo.")


def validar(ruta) -> Path:
    """Solo se aceptan como adjuntos archivos que estén en la carpeta de subidas."""
    from app.agente import rutas

    r = rutas.normalizar(ruta)
    if not r.is_relative_to(CARPETA.resolve(strict=False)) or not r.is_file():
        raise ValueError("Ese adjunto no es válido o ya no existe.")
    return r


def componer(texto: str, adjuntos) -> str:
    """Añade al mensaje la lista de rutas para que BAKI sepa qué leer."""
    if not isinstance(adjuntos, list) or not adjuntos:
        return texto
    if len(adjuntos) > MAX_ADJUNTOS:
        raise ValueError(f"Puedes adjuntar hasta {MAX_ADJUNTOS} archivos por mensaje.")
    lineas = [f"- {validar(a)}" for a in adjuntos]
    return f"{texto or SIN_TEXTO}\n\n{MARCA}\n" + "\n".join(lineas)


def separar(texto: str) -> tuple[str, list[str]]:
    """Inversa de componer: texto visible y nombres de los adjuntos."""
    cuerpo, marca, lista = texto.rpartition(f"\n\n{MARCA}\n")
    if not marca:
        return texto, []
    lineas = lista.splitlines()
    if not lineas or not all(re.match(r"- [A-Za-z]:\\", n) for n in lineas):
        return texto, []
    return cuerpo, [re.split(r"[\\/]", n)[-1] for n in lineas]

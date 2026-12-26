"""Copia propia de las conversaciones de BAKI.

Claude Code borra las conversaciones que llevan 30 días sin usarse
(`cleanupPeriodDays`), también las de BAKI, porque comparten carpeta. Aquí se
guarda una copia en `backend/data/conversaciones` y se repone lo que falte.
La copia solo crece: que un original desaparezca o encoja nunca la borra.
"""

import os
import shutil
import threading
import traceback
import uuid
from pathlib import Path

from app.agente import config as cfg

WORKSPACE = cfg.DATA_DIR / "workspace"
COPIAS = cfg.DATA_DIR / "conversaciones"
_candado = threading.Lock()


def carpeta_sdk() -> Path:
    """Carpeta donde Claude Code guarda las conversaciones de BAKI."""
    from claude_agent_sdk._internal.sessions import _canonicalize_path, _find_project_dir, _get_project_dir

    ruta = _canonicalize_path(str(WORKSPACE))
    return _find_project_dir(ruta) or _get_project_dir(ruta)


def _archivos(base: Path) -> dict[Path, os.stat_result]:
    """Archivos de conversaciones: `<uuid>.jsonl` y lo que haya en `<uuid>/`."""
    salida: dict[Path, os.stat_result] = {}
    if not base.is_dir():
        return salida
    for entrada in base.iterdir():
        try:
            uuid.UUID(entrada.stem if entrada.suffix == ".jsonl" else entrada.name)
        except ValueError:
            continue
        for archivo in entrada.rglob("*") if entrada.is_dir() else [entrada]:
            try:
                if archivo.is_file():
                    salida[archivo.relative_to(base)] = archivo.stat()
            except OSError:
                continue  # Se borró mientras se recorría.
    return salida


def _copiar(origen: Path, destino: Path) -> None:
    """Copia completa o nada: un corte a medias no estropea lo que ya había."""
    destino.parent.mkdir(parents=True, exist_ok=True)
    temporal = destino.with_name(destino.name + ".tmp")
    try:
        shutil.copy2(origen, temporal)
        os.replace(temporal, destino)
    finally:
        temporal.unlink(missing_ok=True)


def _copiar_seguro(origen: Path, destino: Path) -> bool:
    try:
        _copiar(origen, destino)
        return True
    except OSError:
        traceback.print_exc()
        return False


def _reponer(sdk: Path) -> int:
    presentes = _archivos(sdk)
    return sum(_copiar_seguro(COPIAS / rel, sdk / rel) for rel in _archivos(COPIAS) if rel not in presentes)


def _guardar(sdk: Path) -> int:
    copias, hechas = _archivos(COPIAS), 0
    for rel, info in _archivos(sdk).items():
        copia = copias.get(rel)
        if copia and (copia.st_size, copia.st_mtime_ns) == (info.st_size, info.st_mtime_ns):
            continue
        if copia and info.st_size < copia.st_size:
            # Las conversaciones solo crecen. Si encoge, se conserva la versión larga aparte.
            anterior = (COPIAS / rel).with_name(rel.name + ".anterior")
            if not anterior.exists() or anterior.stat().st_size < copia.st_size:
                if not _copiar_seguro(COPIAS / rel, anterior):
                    continue
        hechas += _copiar_seguro(sdk / rel, COPIAS / rel)
    return hechas


def reponer() -> int:
    """Devuelve a su sitio las conversaciones que Claude Code haya borrado."""
    try:
        with _candado:
            return _reponer(carpeta_sdk())
    except Exception:
        traceback.print_exc()
        return 0


def sincronizar() -> tuple[int, int]:
    """Repone lo que falte y copia lo nuevo. Nunca lanza: no debe cortar un turno."""
    try:
        with _candado:
            sdk = carpeta_sdk()
            return _reponer(sdk), _guardar(sdk)
    except Exception:
        traceback.print_exc()
        return 0, 0

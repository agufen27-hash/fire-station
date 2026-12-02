"""
Bitácora de mantenimiento y reparaciones por móvil (SQLite local).

Cada intervención guarda fecha, kilometraje y/o horas de uso, tipo
(Preventivo / Correctivo / Service oficial), descripción de los trabajos,
taller o mecánico responsable y costo. La UI vive en
app/ui/bitacora_movil_view.py; acá está solo la lógica (validación y
consultas) para poder probarla sin Qt.

No reemplaza a los checklists preventivos de la nube
(app/services/mantenimiento_service.py): esto es el historial de trabajos
hechos sobre cada unidad.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import List, Optional

from app.db import get_session
from app.models import TIPOS_MANTENIMIENTO, MantenimientoMovil, Movil

KM_MAXIMO = 5_000_000
HORAS_MAXIMO = 500_000.0
COSTO_MAXIMO = 1_000_000_000.0


@dataclass
class Intervencion:
    """Fila de la bitácora, desacoplada de la sesión de SQLAlchemy."""

    fecha: date
    tipo: str
    descripcion: str
    kilometraje: Optional[int] = None
    horas_uso: Optional[float] = None
    taller: Optional[str] = None
    costo: Optional[float] = None
    id: Optional[int] = None
    movil_id: Optional[int] = None
    registrado_por: str = ""


@dataclass
class ResumenBitacora:
    intervenciones: int = 0
    costo_total: float = 0.0
    ultimo_km: Optional[int] = None
    ultimas_horas: Optional[float] = None
    ultima_fecha: Optional[date] = None


def validar(datos: Intervencion, hoy: Optional[date] = None) -> List[str]:
    """Errores de carga (vacío = válido)."""
    hoy = hoy or date.today()
    errores: List[str] = []
    if datos.fecha is None:
        errores.append("Indicá la fecha de la intervención.")
    elif datos.fecha > hoy:
        errores.append("La fecha no puede ser futura.")
    if datos.tipo not in TIPOS_MANTENIMIENTO:
        errores.append(f"Elegí el tipo de mantenimiento ({' / '.join(TIPOS_MANTENIMIENTO)}).")
    if not (datos.descripcion or "").strip():
        errores.append("Describí los trabajos realizados.")
    if datos.kilometraje is not None and not 0 <= datos.kilometraje <= KM_MAXIMO:
        errores.append("El kilometraje no es válido.")
    if datos.horas_uso is not None and not 0 <= datos.horas_uso <= HORAS_MAXIMO:
        errores.append("Las horas de uso no son válidas.")
    if datos.costo is not None and not 0 <= datos.costo <= COSTO_MAXIMO:
        errores.append("El costo no es válido.")
    return errores


def _desde_fila(fila: MantenimientoMovil) -> Intervencion:
    return Intervencion(
        id=fila.id, movil_id=fila.movil_id, fecha=fila.fecha, tipo=fila.tipo, descripcion=fila.descripcion,
        kilometraje=fila.kilometraje, horas_uso=fila.horas_uso, taller=fila.taller, costo=fila.costo,
        registrado_por=fila.registrado_por.nombre_completo() if fila.registrado_por else "",
    )


def listar(movil_id: int) -> List[Intervencion]:
    """Intervenciones del móvil, la más reciente primero."""
    with get_session() as session:
        filas = (session.query(MantenimientoMovil)
                 .filter(MantenimientoMovil.movil_id == movil_id)
                 .order_by(MantenimientoMovil.fecha.desc(), MantenimientoMovil.id.desc()))
        return [_desde_fila(f) for f in filas]


def resumen(intervenciones: List[Intervencion]) -> ResumenBitacora:
    """Totales para la cabecera de la ficha (`intervenciones` en el orden de listar())."""
    r = ResumenBitacora(intervenciones=len(intervenciones))
    r.costo_total = sum(i.costo or 0.0 for i in intervenciones)
    if intervenciones:
        r.ultima_fecha = intervenciones[0].fecha
    kms = [i.kilometraje for i in intervenciones if i.kilometraje is not None]
    horas = [i.horas_uso for i in intervenciones if i.horas_uso is not None]
    r.ultimo_km = max(kms) if kms else None
    r.ultimas_horas = max(horas) if horas else None
    return r


def contar(movil_id: int) -> int:
    with get_session() as session:
        return session.query(MantenimientoMovil).filter(MantenimientoMovil.movil_id == movil_id).count()


def guardar(movil_id: int, datos: Intervencion, registrado_por_id: Optional[int] = None) -> int:
    """Alta (datos.id None) o edición. Devuelve el id. ValueError si no valida
    o si el móvil / la intervención ya no existen."""
    errores = validar(datos)
    if errores:
        raise ValueError("\n".join(errores))
    with get_session() as session:
        if session.get(Movil, movil_id) is None:
            raise ValueError("La unidad ya no existe.")
        if datos.id is None:
            fila = MantenimientoMovil(movil_id=movil_id, registrado_por_id=registrado_por_id)
            session.add(fila)
        else:
            fila = session.get(MantenimientoMovil, datos.id)
            if fila is None or fila.movil_id != movil_id:
                raise ValueError("La intervención ya no existe.")
        fila.fecha = datos.fecha
        fila.tipo = datos.tipo
        fila.descripcion = datos.descripcion.strip()
        fila.kilometraje = datos.kilometraje
        fila.horas_uso = datos.horas_uso
        fila.taller = (datos.taller or "").strip() or None
        fila.costo = datos.costo
        session.flush()
        return fila.id


def eliminar(intervencion_id: int) -> bool:
    with get_session() as session:
        fila = session.get(MantenimientoMovil, intervencion_id)
        if fila is None:
            return False
        session.delete(fila)
        return True

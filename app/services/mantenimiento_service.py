"""
Checklists y mantenimiento preventivo contra Supabase.

Objetos de Supabase (supabase/migrations/*mantenimiento*):
  * vw_mantenimiento_items         ítems con tareas + evaluación del motor
  * vw_mantenimiento_tareas_item   cada tarea aplicable a cada ítem, con su estado
  * vw_mantenimiento_historial     checklists realizados
  * mantenimiento_registro_tareas  detalle de cada checklist
  * vw_mantenimiento_tareas        plantillas
  * rpc_mantenimiento_registrar           cualquier integrante activo
  * rpc_mantenimiento_tarea_guardar / _desactivar   solo ADMIN
  * mantenimiento_frecuencias      umbrales del semáforo por cadencia (ADMIN)
  * rpc_mantenimiento_importar_tareas     tareas por UNIDAD desde CSV (solo ADMIN, todo o nada;
                                          ver app/services/mantenimiento_csv.py)
  * vw_mantenimiento_preventivos_item / vw_mantenimiento_lecturas_actuales
  * rpc_mantenimiento_lectura_registrar / rpc_mantenimiento_preventivo_ejecutar  (cualquier integrante)
  * rpc_mantenimiento_preventivo_guardar / _desactivar                            (solo ADMIN)

SEMÁFORO por días de calendario en el cuartel desde la última revisión
(umbrales editables; los de fábrica):
    SEMANAL  🟢 < 5 · 🟡 5 a 7 · 🔴 > 7          MENSUAL  🟢 < 25 · 🟡 25 a 29 · 🔴 >= 30
`semaforo_por_dias` es la misma regla que fs_estado_por_dias / fs_semaforo.

PREVENTIVOS: cada N km de odómetro / N horas de bomba o motor y/o cada N días
("lo que ocurra primero"). Una lectura de medidor no puede bajar (salvo
corrección de un ADMIN con motivo). Todo registro queda firmado e inmutable.

Motor de estado: vive en la base (mantenimiento_get_estado_general /
mantenimiento_aplicar_estado + pg_cron cada 15 min), así un vencimiento saca
de servicio un ítem aunque nadie tenga la app abierta. `get_estado_general`
de este módulo es la MISMA regla en Python: la UI la usa para anticipar, antes
de enviar un checklist, si el ítem va a quedar fuera de servicio.

  tarea CRÍTICA con FALLA o VENCIDA  -> FUERA_DE_SERVICIO
  otra tarea con FALLA o VENCIDA     -> CON_OBSERVACIONES
  si no                              -> OPERATIVO

Llamadas bloqueantes: la UI las corre en un TareaSupabase (QThread). Sin
conexión: las lecturas fallan con SupabaseSyncError (la UI conserva lo último
mostrado) y las escrituras no se pierden (el formulario queda abierto con lo
cargado para reintentar).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Dict, Iterable, List, Mapping, Optional

from app.core.roles import ROL_ADMIN, normalizar_rol
from app.services.libro_guardia_service import TZ_CUARTEL
from app.services.supabase_rest import ClienteSupabaseRest, SupabaseRechazo

DIARIA, SEMANAL, MENSUAL = "DIARIA", "SEMANAL", "MENSUAL"
FRECUENCIAS = {DIARIA: "Diarias", SEMANAL: "Semanales", MENSUAL: "Mensuales"}
AYUDA_FRECUENCIA = {
    DIARIA: "Parte de guardia / antes de salir",
    SEMANAL: "Mecánica y comunicaciones",
    MENSUAL: "Vencimientos, EPP y tubos de oxígeno",
}

# Estado de una tarea para un ítem (vw_mantenimiento_tareas_item.estado_tarea)
AL_DIA, POR_VENCER, PENDIENTE, VENCIDA, FALLA = "AL_DIA", "POR_VENCER", "PENDIENTE", "VENCIDA", "FALLA"
ESTADOS_TAREA = {AL_DIA: "Al día", POR_VENCER: "Por vencer", PENDIENTE: "Pendiente",
                 VENCIDA: "Vencida", FALLA: "Con falla"}
TONO_ESTADO_TAREA = {AL_DIA: "ok", POR_VENCER: "info", PENDIENTE: "neutro", VENCIDA: "error", FALLA: "error"}
GRAVEDAD = {AL_DIA: 0, POR_VENCER: 1, PENDIENTE: 2, VENCIDA: 3, FALLA: 4}
ESTADOS_MALOS = (VENCIDA, FALLA)

# Respuesta de cada tarea en un checklist
OK, FALLA_RESPUESTA, NO_APLICA = "OK", "FALLA", "NO_APLICA"
RESPUESTAS = {OK: "OK", FALLA_RESPUESTA: "Falla", NO_APLICA: "N/A"}

# Estado general (motor)
OPERATIVO, CON_OBSERVACIONES, FUERA_DE_SERVICIO = "OPERATIVO", "CON_OBSERVACIONES", "FUERA_DE_SERVICIO"
ESTADOS_GENERALES = {OPERATIVO: "Operativo", CON_OBSERVACIONES: "Con observaciones",
                     FUERA_DE_SERVICIO: "Fuera de servicio"}
TONO_ESTADO_GENERAL = {OPERATIVO: "ok", CON_OBSERVACIONES: "alerta", FUERA_DE_SERVICIO: "error"}

RESULTADOS = {"APROBADO": "Aprobado", "CON_OBSERVACIONES": "Con observaciones", "FALLIDO": "Fallido"}
TONO_RESULTADO = {"APROBADO": "ok", "CON_OBSERVACIONES": "alerta", "FALLIDO": "error"}

MOTIVOS = {
    "SIN_OPERADOR": "Identificate como operador (chip 👤 de la barra superior) para firmar la revisión.",
    "OPERADOR_DESCONOCIDO":
        "Tu usuario no figura (o está inactivo) en la nube: sincronizá el padrón "
        "(Personal y Unidades → ☁️ Sincronizar a Cloud).",
    "OPERADOR_NO_ADMIN":
        "La nube no te reconoce como Administrador. Si te asignaron el rol hace poco, sincronizá el padrón.",
    "FRECUENCIA_INVALIDA": "Cadencia inválida.",
    "ITEM_INEXISTENTE_O_DADO_DE_BAJA": "El ítem ya no existe o fue dado de baja. Actualizá la lista.",
    "RESPUESTAS_INVALIDAS": "Respuestas inválidas.",
    "SIN_TAREAS": "Ese ítem no tiene tareas para esta cadencia.",
    "TAREA_AJENA": "Las tareas cambiaron mientras completabas la revisión: cerrala y volvé a abrirla.",
    "RESPUESTAS_INCOMPLETAS": "Falta responder tareas: todas son obligatorias (OK, Falla o N/A).",
    "FALTA_OBSERVACION_FALLA": "Toda falla necesita una observación (qué se encontró).",
    "DATOS_INCOMPLETOS": "Faltan el título o la frecuencia de la tarea.",
    "ALCANCE_INVALIDO": "La tarea va asociada a UNA categoría o a UN ítem puntual.",
    "DATOS_INVALIDOS": "Algún dato de la tarea no es válido.",
    "TAREA_INEXISTENTE": "La tarea ya no existe o fue desactivada. Actualizá la lista.",
    "FECHA_FUERA_DE_RANGO": "La fecha y hora del registro no es válida (¿el reloj de la PC está bien?).",
    "ORIGEN_INVALIDO": "Origen del registro inválido.",
    "MEDIDOR_INVALIDO": "Medidor inválido.",
    "VALOR_INVALIDO": "El valor del medidor no es válido.",
    "LECTURA_MENOR_A_LA_ANTERIOR":
        "La lectura es menor que la anterior. Si la anterior estaba mal, un Administrador la corrige con motivo.",
    "CORRECCION_SOLO_ADMIN": "Corregir una lectura hacia atrás requiere rol Administrador.",
    "FALTA_MOTIVO_CORRECCION": "Indicá el motivo de la corrección.",
    "PREVENTIVO_INEXISTENTE": "El preventivo ya no existe o fue desactivado. Actualizá la lista.",
    "PREVENTIVO_NO_APLICA": "Ese preventivo no corresponde a este ítem.",
    "FALTA_VALOR_MEDIDOR": "Indicá la lectura del medidor al momento del service.",
    "REGISTRO_INEXISTENTE": "El registro no existe.",
    "TIPO_INVALIDO": "Tipo de registro inválido.",
    "UNIDAD_INEXISTENTE": "La unidad ya no existe o fue dada de baja. Actualizá la lista.",
    "SIN_FILAS": "El archivo no tiene tareas.",
    "DEMASIADAS_FILAS": "El archivo supera las 5000 tareas.",
}

# -- Semáforo -----------------------------------------------------------------------
VERDE, AMARILLO, ROJO = "VERDE", "AMARILLO", "ROJO"
SEMAFOROS = {VERDE: "🟢", AMARILLO: "🟡", ROJO: "🔴"}
TONO_SEMAFORO = {VERDE: "ok", AMARILLO: "alerta", ROJO: "error"}
# (amarillo desde, rojo desde) en días; los reales vienen de mantenimiento_frecuencias.
UMBRALES_FABRICA = {DIARIA: (1, 2), SEMANAL: (5, 8), MENSUAL: (25, 30)}

MEDIDORES = {"ODOMETRO_KM": "Odómetro (km)", "HORAS_BOMBA": "Horas de bomba", "HORAS_MOTOR": "Horas de motor"}
UNIDAD_MEDIDOR = {"ODOMETRO_KM": "km", "HORAS_BOMBA": "h", "HORAS_MOTOR": "h"}


def semaforo_de_estado(estado: str) -> str:
    """Igual que fs_semaforo: AL_DIA verde; POR_VENCER / PENDIENTE amarillo; resto rojo."""
    if estado == AL_DIA:
        return VERDE
    if estado in (POR_VENCER, PENDIENTE):
        return AMARILLO
    return ROJO


def estado_por_dias(frecuencia: str, dias: int, nunca_hecha: bool = False,
                    umbrales: Optional[Mapping[str, tuple]] = None) -> str:
    """Igual que fs_estado_por_dias."""
    amarillo, rojo = (umbrales or UMBRALES_FABRICA)[frecuencia]
    if dias >= rojo:
        return VENCIDA
    if nunca_hecha:
        return PENDIENTE
    if dias >= amarillo:
        return POR_VENCER
    return AL_DIA


def semaforo_por_dias(frecuencia: str, dias: int, umbrales: Optional[Mapping[str, tuple]] = None) -> str:
    return semaforo_de_estado(estado_por_dias(frecuencia, dias, False, umbrales))


class MantenimientoError(SupabaseRechazo):
    """Operación de mantenimiento rechazada (permisos o datos)."""


def _fecha(texto: Optional[str]) -> Optional[datetime]:
    return datetime.fromisoformat(texto).astimezone(TZ_CUARTEL) if texto else None


# =============================================================================
# Modelos
# =============================================================================

@dataclass(frozen=True)
class ResumenFrecuencia:
    total: int = 0
    al_dia: int = 0
    por_vencer: int = 0
    pendientes: int = 0
    vencidas: int = 0
    fallas: int = 0
    criticas_mal: int = 0
    ultima_revision: Optional[datetime] = None
    proximo_vencimiento: Optional[datetime] = None

    @property
    def estado(self) -> str:
        """Estado de la cadencia para el ítem (el peor de sus tareas)."""
        if self.fallas:
            return FALLA
        if self.vencidas:
            return VENCIDA
        if self.pendientes:
            return PENDIENTE
        if self.por_vencer:
            return POR_VENCER
        return AL_DIA

    @classmethod
    def desde(cls, datos: Mapping[str, Any]) -> "ResumenFrecuencia":
        enteros = {k: int(datos.get(k) or 0) for k in
                   ("total", "al_dia", "por_vencer", "pendientes", "vencidas", "fallas", "criticas_mal")}
        return cls(**enteros, ultima_revision=_fecha(datos.get("ultima_revision")),
                   proximo_vencimiento=_fecha(datos.get("proximo_vencimiento")))


@dataclass(frozen=True)
class EstadoItem:
    id: str
    codigo_qr: str
    nombre: str
    categoria: str
    ubicacion: str
    estado: str                         # estado del inventario
    fuera_servicio_automatico: bool
    motivo_estado: Optional[str]
    estado_general: str                 # evaluación del motor
    motivos: List[Dict[str, Any]] = field(default_factory=list)
    por_frecuencia: Dict[str, ResumenFrecuencia] = field(default_factory=dict)

    def resumen(self, frecuencia: str) -> Optional[ResumenFrecuencia]:
        return self.por_frecuencia.get(frecuencia)


def estado_item_desde_fila(fila: Mapping[str, Any]) -> EstadoItem:
    return EstadoItem(
        id=str(fila["id"]), codigo_qr=fila.get("codigo_qr") or "", nombre=fila.get("nombre") or "",
        categoria=fila.get("categoria") or "OTRO", ubicacion=fila.get("ubicacion") or "",
        estado=fila.get("estado") or "OPERATIVO",
        fuera_servicio_automatico=bool(fila.get("fuera_servicio_automatico")),
        motivo_estado=fila.get("motivo_estado"),
        estado_general=fila.get("estado_general") or OPERATIVO,
        motivos=list(fila.get("motivos") or []),
        por_frecuencia={f: ResumenFrecuencia.desde(d) for f, d in (fila.get("por_frecuencia") or {}).items()},
    )


@dataclass(frozen=True)
class TareaItem:
    tarea_id: str
    frecuencia: str
    titulo: str
    descripcion: Optional[str]
    critica: bool
    orden: int
    estado_tarea: str
    ultimo_estado: Optional[str]
    ultima_fecha: Optional[datetime]
    ultimo_responsable: Optional[str]
    ultima_observacion: Optional[str]
    vence_at: Optional[datetime]
    dias_transcurridos: Optional[int] = None
    semaforo: Optional[str] = None


def tarea_item_desde_fila(fila: Mapping[str, Any]) -> TareaItem:
    return TareaItem(
        tarea_id=str(fila["tarea_id"]), frecuencia=fila["frecuencia"], titulo=fila.get("titulo") or "",
        descripcion=fila.get("descripcion"), critica=bool(fila.get("critica")), orden=int(fila.get("orden") or 0),
        estado_tarea=fila.get("estado_tarea") or PENDIENTE, ultimo_estado=fila.get("ultimo_estado"),
        ultima_fecha=_fecha(fila.get("ultima_fecha")), ultimo_responsable=fila.get("ultimo_responsable"),
        ultima_observacion=fila.get("ultima_observacion"), vence_at=_fecha(fila.get("vence_at")),
        dias_transcurridos=fila.get("dias_transcurridos"),
        semaforo=fila.get("semaforo") or semaforo_de_estado(fila.get("estado_tarea") or PENDIENTE),
    )


@dataclass(frozen=True)
class RegistroHistorial:
    id: str
    item_id: str
    item: str
    codigo_qr: str
    frecuencia: str
    fecha_hora: datetime
    resultado: str
    observaciones: Optional[str]
    responsable: Optional[str]
    tareas: int
    fallas: int


def registro_desde_fila(fila: Mapping[str, Any]) -> RegistroHistorial:
    return RegistroHistorial(
        id=str(fila["id"]), item_id=str(fila["item_id"]), item=fila.get("item") or "",
        codigo_qr=fila.get("codigo_qr") or "", frecuencia=fila["frecuencia"], fecha_hora=_fecha(fila["fecha_hora"]),
        resultado=fila.get("resultado") or "APROBADO", observaciones=fila.get("observaciones"),
        responsable=fila.get("responsable"), tareas=int(fila.get("tareas") or 0), fallas=int(fila.get("fallas") or 0),
    )


@dataclass(frozen=True)
class TareaPlantilla:
    id: str
    titulo: str
    descripcion: Optional[str]
    frecuencia: str
    critica: bool
    categoria: Optional[str]
    item_id: Optional[str]
    item_nombre: Optional[str]
    orden: int
    activo: bool
    ubicacion_id: Optional[str] = None
    ubicacion_nombre: Optional[str] = None
    codigo_externo: Optional[str] = None
    prioridad: Optional[str] = None

    @property
    def alcance(self) -> str:
        if self.ubicacion_id:
            return f"Unidad: {self.ubicacion_nombre or self.ubicacion_id}"
        if self.item_id:
            return f"Ítem: {self.item_nombre or self.item_id}"
        from app.services.inventario_service import CATEGORIAS

        return f"Categoría: {CATEGORIAS.get(self.categoria or '', self.categoria or '—')}"


def plantilla_desde_fila(fila: Mapping[str, Any]) -> TareaPlantilla:
    return TareaPlantilla(
        id=str(fila["id"]), titulo=fila.get("titulo") or "", descripcion=fila.get("descripcion"),
        frecuencia=fila["frecuencia"], critica=bool(fila.get("critica")), categoria=fila.get("categoria"),
        item_id=fila.get("item_id"), item_nombre=fila.get("item_nombre"), orden=int(fila.get("orden") or 100),
        activo=bool(fila.get("activo", True)), ubicacion_id=fila.get("ubicacion_id"),
        ubicacion_nombre=fila.get("ubicacion_nombre"), codigo_externo=fila.get("codigo_externo"),
        prioridad=fila.get("prioridad"),
    )


RESUELTO_ITEM, RESUELTO_SUBUBICACION, RESUELTO_UBICACION, RESUELTO_ERA_SERIE = "ITEM", "SUBUBICACION", "UBICACION", "ERA"


@dataclass(frozen=True)
class ResolucionQr:
    """A qué apunta un código leído. ITEM / ERA -> `item_codigo` (su ficha);
    SUBUBICACION / UBICACION -> un lugar del inventario (se muestra filtrado)."""
    tipo: str
    codigo: str
    item_codigo: Optional[str] = None
    ubicacion_id: Optional[str] = None
    sububicacion_id: Optional[str] = None
    titulo: str = ""

    @property
    def es_lugar(self) -> bool:
        return self.tipo in (RESUELTO_SUBUBICACION, RESUELTO_UBICACION)


@dataclass(frozen=True)
class FichaActivo:
    """Lo que se abre al escanear un QR: el activo, su evaluación y sus tareas."""
    item: Any                            # app.services.inventario_service.ItemInventario
    estado: Optional[EstadoItem]         # None si el ítem no tiene tareas de mantenimiento
    tareas: List[TareaItem]

    def resumen(self, frecuencia: str) -> Optional[ResumenFrecuencia]:
        return self.estado.resumen(frecuencia) if self.estado else None

    @property
    def frecuencia_mas_urgente(self) -> Optional[str]:
        """La cadencia a revisar primero (falla > vencida > pendiente > por vencer)."""
        candidatas = [(GRAVEDAD[r.estado], f) for f in FRECUENCIAS if (r := self.resumen(f)) and r.estado != AL_DIA]
        return max(candidatas)[1] if candidatas else None


@dataclass(frozen=True)
class ResultadoChecklist:
    registro_id: str
    resultado: str
    estado_general: str
    estado_item: str
    cambio_estado: bool
    motivos: List[Dict[str, Any]]
    encolado: bool = False          # sin red: quedó en la cola local, se sincroniza solo


@dataclass(frozen=True)
class Frecuencia:
    frecuencia: str
    amarillo_desde_dias: int
    rojo_desde_dias: int

    def describir(self) -> str:
        return (f"🟢 menos de {self.amarillo_desde_dias} días · 🟡 {self.amarillo_desde_dias} a "
                f"{self.rojo_desde_dias - 1} · 🔴 {self.rojo_desde_dias} o más")


@dataclass(frozen=True)
class PreventivoItem:
    """Un preventivo aplicado a un ítem (vw_mantenimiento_preventivos_item)."""
    item_id: str
    preventivo_id: str
    titulo: str
    descripcion: Optional[str]
    medidor: Optional[str]
    intervalo: Optional[float]
    aviso_antes: float
    intervalo_dias: Optional[int]
    aviso_dias: int
    critica: bool
    lectura_actual: Optional[float]
    ultima_fecha: Optional[datetime]
    ultimo_valor: Optional[float]
    ultimo_responsable: Optional[str]
    proximo_valor: Optional[float]
    restante: Optional[float]
    proxima_fecha: Optional[str]
    dias_restantes: Optional[int]
    estado: str
    semaforo: str

    def describir_intervalo(self) -> str:
        partes = []
        if self.medidor and self.intervalo:
            partes.append(f"cada {_num(self.intervalo)} {UNIDAD_MEDIDOR.get(self.medidor, '')}".strip())
        if self.intervalo_dias:
            partes.append(f"cada {self.intervalo_dias} días")
        return " o ".join(partes) + (" (lo que ocurra primero)" if len(partes) > 1 else "")

    def describir_vencimiento(self) -> str:
        if self.ultima_fecha is None:
            return "Sin service registrado: cargá el último como punto de partida."
        partes = []
        if self.restante is not None:
            u = UNIDAD_MEDIDOR.get(self.medidor or "", "")
            partes.append(f"faltan {_num(self.restante)} {u}" if self.restante > 0
                          else f"excedido {_num(-self.restante)} {u}")
        elif self.medidor and self.lectura_actual is None:
            partes.append("sin lectura del medidor")
        if self.dias_restantes is not None:
            partes.append(f"faltan {self.dias_restantes} días" if self.dias_restantes > 0
                          else f"vencido hace {-self.dias_restantes} días")
        return " · ".join(partes)


def _num(valor: Optional[float]) -> str:
    if valor is None:
        return "—"
    texto = f"{valor:,.1f}".replace(",", "_").replace(".", ",").replace("_", ".")
    return texto[:-2] if texto.endswith(",0") else texto


def _float(v: Any) -> Optional[float]:
    return None if v is None else float(v)


def preventivo_item_desde_fila(f: Mapping[str, Any]) -> PreventivoItem:
    return PreventivoItem(
        item_id=str(f["item_id"]), preventivo_id=str(f["preventivo_id"]), titulo=f.get("titulo") or "",
        descripcion=f.get("descripcion"), medidor=f.get("medidor"), intervalo=_float(f.get("intervalo")),
        aviso_antes=float(f.get("aviso_antes") or 0), intervalo_dias=f.get("intervalo_dias"),
        aviso_dias=int(f.get("aviso_dias") or 0), critica=bool(f.get("critica")),
        lectura_actual=_float(f.get("lectura_actual")), ultima_fecha=_fecha(f.get("ultima_fecha")),
        ultimo_valor=_float(f.get("ultimo_valor")), ultimo_responsable=f.get("ultimo_responsable"),
        proximo_valor=_float(f.get("proximo_valor")), restante=_float(f.get("restante")),
        proxima_fecha=f.get("proxima_fecha"), dias_restantes=f.get("dias_restantes"),
        estado=f.get("estado") or PENDIENTE, semaforo=f.get("semaforo") or AMARILLO,
    )


@dataclass(frozen=True)
class PlantillaPreventivo:
    id: str
    titulo: str
    descripcion: Optional[str]
    categoria: Optional[str]
    item_id: Optional[str]
    medidor: Optional[str]
    intervalo: Optional[float]
    aviso_antes: float
    intervalo_dias: Optional[int]
    aviso_dias: int
    critica: bool
    orden: int
    activo: bool


def plantilla_preventivo_desde_fila(f: Mapping[str, Any]) -> PlantillaPreventivo:
    return PlantillaPreventivo(
        id=str(f["id"]), titulo=f.get("titulo") or "", descripcion=f.get("descripcion"),
        categoria=f.get("categoria"), item_id=f.get("item_id"), medidor=f.get("medidor"),
        intervalo=_float(f.get("intervalo")), aviso_antes=float(f.get("aviso_antes") or 0),
        intervalo_dias=f.get("intervalo_dias"), aviso_dias=int(f.get("aviso_dias") or 0),
        critica=bool(f.get("critica")), orden=int(f.get("orden") or 100), activo=bool(f.get("activo", True)),
    )


@dataclass(frozen=True)
class LecturaMedidor:
    item_id: str
    medidor: str
    valor: float
    fecha_hora: Optional[datetime]
    responsable: Optional[str]


@dataclass(frozen=True)
class ResultadoFirmado:
    """Respuesta de un registro firmado (lectura / preventivo / recarga ERA)."""
    id: str
    huella: Optional[str]
    ya_aplicado: bool = False
    encolado: bool = False
    extra: Dict[str, Any] = field(default_factory=dict)


# =============================================================================
# Motor (espejo en Python de mantenimiento_get_estado_general)
# =============================================================================

def get_estado_general(tareas: Iterable[TareaItem]) -> str:
    """Misma regla que la base, sobre las tareas de un ítem."""
    tareas = list(tareas)
    if any(t.critica and t.estado_tarea in ESTADOS_MALOS for t in tareas):
        return FUERA_DE_SERVICIO
    if any(t.estado_tarea in ESTADOS_MALOS for t in tareas):
        return CON_OBSERVACIONES
    return OPERATIVO


def resultado_checklist(tareas: Iterable[TareaItem], respuestas: Mapping[str, str]) -> str:
    """APROBADO / CON_OBSERVACIONES / FALLIDO, como lo calcula la RPC."""
    criticas = {t.tarea_id for t in tareas if t.critica}
    fallas = {tid for tid, r in respuestas.items() if r == FALLA_RESPUESTA}
    if fallas & criticas:
        return "FALLIDO"
    return "CON_OBSERVACIONES" if fallas else "APROBADO"


def prever_estado_general(tareas_item: Iterable[TareaItem], respuestas: Mapping[str, str]) -> str:
    """Estado general que quedaría si se envía `respuestas` (tarea_id -> OK/FALLA/NO_APLICA)
    sobre las tareas del ítem: las respondidas pasan a AL_DIA o FALLA; el resto
    (otras cadencias) queda como está."""
    simuladas = []
    for t in tareas_item:
        respuesta = respuestas.get(t.tarea_id)
        if respuesta is None:
            simuladas.append(t)
        else:
            nuevo = FALLA if respuesta == FALLA_RESPUESTA else AL_DIA
            simuladas.append(replace(t, estado_tarea=nuevo))
    return get_estado_general(simuladas)


def exigir_operador(operador_id: Optional[int]) -> None:
    if operador_id is None:
        raise MantenimientoError(MOTIVOS["SIN_OPERADOR"])


def exigir_admin(rol: Optional[str], operador_id: Optional[int]) -> None:
    exigir_operador(operador_id)
    if normalizar_rol(rol) != ROL_ADMIN:
        raise MantenimientoError("Editar las plantillas de mantenimiento requiere rol Administrador.")


def validar_respuestas(tareas: Iterable[TareaItem], respuestas: Mapping[str, str],
                       observaciones: Mapping[str, str]) -> Optional[str]:
    """Validación local (la base vuelve a validar): texto del primer problema o None."""
    tareas = list(tareas)
    faltan = [t.titulo for t in tareas if respuestas.get(t.tarea_id) not in RESPUESTAS]
    if faltan:
        return f"Falta responder {len(faltan)} tarea(s): {faltan[0]}" + ("…" if len(faltan) > 1 else "")
    for t in tareas:
        if respuestas[t.tarea_id] == FALLA_RESPUESTA and not (observaciones.get(t.tarea_id) or "").strip():
            return f"Describí la falla de «{t.titulo}»."
    return None


# =============================================================================
# Cliente
# =============================================================================

class MantenimientoCliente(ClienteSupabaseRest):
    def _exigir_ok(self, resultado: Any) -> Dict[str, Any]:  # type: ignore[override]
        return ClienteSupabaseRest._exigir_ok(resultado, MOTIVOS, MantenimientoError)

    # -- Lecturas ----------------------------------------------------------------

    def items(self) -> List[EstadoItem]:
        filas = self._pedir("GET", "vw_mantenimiento_items", params={"select": "*", "order": "nombre.asc"}) or []
        return [estado_item_desde_fila(f) for f in filas]

    def tareas_item(self, item_id: str, frecuencia: Optional[str] = None) -> List[TareaItem]:
        params = {"select": "*", "item_id": f"eq.{item_id}", "order": "frecuencia.asc,orden.asc,titulo.asc"}
        if frecuencia:
            params["frecuencia"] = f"eq.{frecuencia}"
        return [tarea_item_desde_fila(f) for f in self._pedir("GET", "vw_mantenimiento_tareas_item", params=params) or []]

    def historial(self, item_id: Optional[str] = None, limite: int = 200) -> List[RegistroHistorial]:
        params = {"select": "*", "order": "fecha_hora.desc", "limit": str(limite)}
        if item_id:
            params["item_id"] = f"eq.{item_id}"
        return [registro_desde_fila(f) for f in self._pedir("GET", "vw_mantenimiento_historial", params=params) or []]

    def resolver_codigo(self, codigo: str) -> ResolucionQr:
        """Mismo orden que fs_panel_qr: ítem / vehículo / cilindro por su código >
        cajón (A1-S01) > ubicación sin vehículo (DEP) > N° de serie de un cilindro ERA.
        Solo lecturas GET: funciona también con la caché offline."""
        from app.services.qr_service import clave_serie

        filas = self._pedir("GET", "vw_inventario_cuartel", params={
            "select": "codigo_qr,nombre", "codigo_qr": f"eq.{codigo}", "limit": "1"}) or []
        if filas:
            return ResolucionQr(RESUELTO_ITEM, codigo, item_codigo=codigo, titulo=filas[0].get("nombre") or "")

        def leer(tabla: str, params: Dict[str, str]) -> List[Dict[str, Any]]:
            try:
                return self._pedir("GET", tabla, params=params) or []
            except Exception:  # noqa: BLE001 - base sin la columna / vista nueva: se sigue buscando
                return []

        subs = leer("inventario_sububicaciones", {"select": "id,ubicacion_id,nombre,codigo,activo",
                                                  "codigo": f"eq.{codigo}", "limit": "1"})
        if subs:
            sub = subs[0]
            if not sub.get("activo", True):
                raise MantenimientoError(f"El cajón {codigo} («{sub.get('nombre')}») está dado de baja.")
            return ResolucionQr(RESUELTO_SUBUBICACION, codigo, ubicacion_id=str(sub["ubicacion_id"]),
                                sububicacion_id=str(sub["id"]), titulo=sub.get("nombre") or "")
        ubics = leer("vw_inventario_ubicaciones", {"select": "id,codigo,nombre", "codigo": f"eq.{codigo}",
                                                   "activo": "is.true", "limit": "1"})
        if ubics:
            return ResolucionQr(RESUELTO_UBICACION, codigo, ubicacion_id=str(ubics[0]["id"]),
                                titulo=ubics[0].get("nombre") or "")
        clave = clave_serie(codigo)
        if clave:
            cilindros = leer("vw_era_cilindros", {"select": "codigo_qr,numero_serie,nombre,activo",
                                                  "order": "activo.desc"})
            for c in cilindros:
                if clave_serie(c.get("numero_serie")) == clave and c.get("codigo_qr"):
                    return ResolucionQr(RESUELTO_ERA_SERIE, codigo, item_codigo=c["codigo_qr"],
                                        titulo=c.get("nombre") or "")
        raise MantenimientoError(f"No hay ningún activo, cajón ni cilindro con el código {codigo}.")

    def ficha_por_codigo(self, codigo: str) -> FichaActivo:
        """Busca el activo por su código QR (exacto, ya normalizado)."""
        from app.services.inventario_service import item_desde_fila

        filas = self._pedir("GET", "vw_inventario_cuartel", params={
            "select": "*", "codigo_qr": f"eq.{codigo}", "limit": "1"}) or []
        if not filas:
            raise MantenimientoError(f"No hay ningún activo con el código {codigo}.")
        item = item_desde_fila(filas[0])
        if not item.activo:
            raise MantenimientoError(f"El activo {codigo} («{item.nombre}») está dado de baja"
                                     + (f": {item.motivo_baja}" if item.motivo_baja else "."))
        estados = self._pedir("GET", "vw_mantenimiento_items", params={
            "select": "*", "id": f"eq.{item.id}", "limit": "1"}) or []
        return FichaActivo(item=item, estado=estado_item_desde_fila(estados[0]) if estados else None,
                           tareas=self.tareas_item(item.id))

    def detalle_registro(self, registro_id: str) -> List[Dict[str, Any]]:
        return self._pedir("GET", "mantenimiento_registro_tareas", params={
            "select": "titulo,critica,estado,observacion", "registro_id": f"eq.{registro_id}",
            "order": "critica.desc,titulo.asc"}) or []

    def plantillas(self, incluir_inactivas: bool = False) -> List[TareaPlantilla]:
        params = {"select": "*", "order": "frecuencia.asc,orden.asc,titulo.asc"}
        if not incluir_inactivas:
            params["activo"] = "is.true"
        return [plantilla_desde_fila(f) for f in self._pedir("GET", "vw_mantenimiento_tareas", params=params) or []]

    # -- Escrituras ----------------------------------------------------------------

    def registrar(self, operador_id: Optional[int], item_id: str, frecuencia: str,
                  respuestas: Mapping[str, str], observaciones_tareas: Mapping[str, str],
                  observaciones: str = "") -> ResultadoChecklist:
        exigir_operador(operador_id)
        cuerpo = [{"tarea_id": tid, "estado": estado,
                   "observacion": (observaciones_tareas.get(tid) or "").strip()}
                  for tid, estado in respuestas.items()]
        r = self._rpc_escritura("rpc_mantenimiento_registrar", {
            "p_operador_id": operador_id, "p_item_id": item_id, "p_frecuencia": frecuencia,
            "p_respuestas": cuerpo, "p_observaciones": observaciones.strip(),
            "p_fecha_hora": datetime.now(TZ_CUARTEL).isoformat(),   # hora real aunque se envíe después
            "p_cliente_id": str(uuid.uuid4()),
        }, f"revisión {FRECUENCIAS.get(frecuencia, frecuencia).lower()}")
        if r is None:
            fallas = any(e == FALLA_RESPUESTA for e in respuestas.values())
            return ResultadoChecklist(registro_id="", resultado="CON_OBSERVACIONES" if fallas else "APROBADO",
                                      estado_general="", estado_item="", cambio_estado=False, motivos=[],
                                      encolado=True)
        r = self._exigir_ok(r)
        return ResultadoChecklist(
            registro_id=str(r["registro_id"]), resultado=r["resultado"], estado_general=r["estado_general"],
            estado_item=r["estado_item"], cambio_estado=bool(r.get("cambio_estado")),
            motivos=list(r.get("motivos") or []))

    def guardar_plantilla(self, operador_id: Optional[int], rol: Optional[str], datos: Mapping[str, Any],
                          tarea_id: Optional[str] = None) -> TareaPlantilla:
        exigir_admin(rol, operador_id)
        r = self._exigir_ok(self._rpc("rpc_mantenimiento_tarea_guardar", {
            "p_operador_id": operador_id, "p_id": tarea_id, "p_datos": dict(datos)}))
        return plantilla_desde_fila(r["tarea"])

    def desactivar_plantilla(self, operador_id: Optional[int], rol: Optional[str], tarea_id: str) -> None:
        exigir_admin(rol, operador_id)
        self._exigir_ok(self._rpc("rpc_mantenimiento_tarea_desactivar",
                                  {"p_operador_id": operador_id, "p_id": tarea_id}))

    # -- Semáforos -------------------------------------------------------------------

    def frecuencias(self) -> List[Frecuencia]:
        filas = self._pedir("GET", "mantenimiento_frecuencias", params={
            "select": "frecuencia,amarillo_desde_dias,rojo_desde_dias"}) or []
        orden = list(FRECUENCIAS)
        return sorted((Frecuencia(f["frecuencia"], int(f["amarillo_desde_dias"]), int(f["rojo_desde_dias"]))
                       for f in filas), key=lambda f: orden.index(f.frecuencia) if f.frecuencia in orden else 99)

    def guardar_frecuencia(self, operador_id: Optional[int], rol: Optional[str], frecuencia: str,
                           amarillo_desde_dias: int, rojo_desde_dias: int) -> Frecuencia:
        exigir_admin(rol, operador_id)
        if not 0 <= amarillo_desde_dias < rojo_desde_dias:
            raise MantenimientoError("El amarillo tiene que empezar antes que el rojo.")
        r = self._exigir_ok(self._rpc("rpc_mantenimiento_frecuencia_guardar", {
            "p_operador_id": operador_id, "p_frecuencia": frecuencia,
            "p_datos": {"amarillo_desde_dias": amarillo_desde_dias, "rojo_desde_dias": rojo_desde_dias}}))
        f = r["frecuencia"]
        return Frecuencia(f["frecuencia"], int(f["amarillo_desde_dias"]), int(f["rojo_desde_dias"]))

    # -- Preventivos y medidores ---------------------------------------------------------

    def preventivos_item(self, item_id: Optional[str] = None) -> List[PreventivoItem]:
        params = {"select": "*", "order": "critica.desc,orden.asc,titulo.asc"}
        if item_id:
            params["item_id"] = f"eq.{item_id}"
        return [preventivo_item_desde_fila(f)
                for f in self._pedir("GET", "vw_mantenimiento_preventivos_item", params=params) or []]

    def lecturas_actuales(self, item_id: str) -> List[LecturaMedidor]:
        filas = self._pedir("GET", "vw_mantenimiento_lecturas_actuales", params={
            "select": "*", "item_id": f"eq.{item_id}"}) or []
        return [LecturaMedidor(str(f["item_id"]), f["medidor"], float(f["valor"]), _fecha(f.get("fecha_hora")),
                               f.get("responsable")) for f in filas]

    def plantillas_preventivos(self, incluir_inactivos: bool = False) -> List[PlantillaPreventivo]:
        params = {"select": "*", "order": "orden.asc,titulo.asc"}
        if not incluir_inactivos:
            params["activo"] = "is.true"
        return [plantilla_preventivo_desde_fila(f)
                for f in self._pedir("GET", "mantenimiento_preventivos", params=params) or []]

    def registrar_lectura(self, operador_id: Optional[int], item_id: str, medidor: str, valor: float,
                          correccion: bool = False, motivo_correccion: str = "",
                          rol: Optional[str] = None) -> ResultadoFirmado:
        exigir_operador(operador_id)
        if medidor not in MEDIDORES:
            raise MantenimientoError(MOTIVOS["MEDIDOR_INVALIDO"])
        if valor is None or valor < 0:
            raise MantenimientoError(MOTIVOS["VALOR_INVALIDO"])
        if correccion:
            exigir_admin(rol, operador_id)
            if not motivo_correccion.strip():
                raise MantenimientoError(MOTIVOS["FALTA_MOTIVO_CORRECCION"])
        args = {"p_operador_id": operador_id, "p_item_id": item_id, "p_medidor": medidor, "p_valor": valor,
                "p_fecha_hora": datetime.now(TZ_CUARTEL).isoformat(), "p_cliente_id": str(uuid.uuid4()),
                "p_correccion": correccion, "p_motivo_correccion": motivo_correccion.strip() or None}
        # Una corrección no se encola: el ADMIN tiene que ver el resultado en el momento.
        r = (self._rpc("rpc_mantenimiento_lectura_registrar", args) if correccion
             else self._rpc_escritura("rpc_mantenimiento_lectura_registrar", args,
                                      f"lectura {MEDIDORES[medidor].lower()}"))
        if r is None:
            return ResultadoFirmado(id="", huella=None, encolado=True)
        r = self._exigir_ok(r)
        return ResultadoFirmado(id=str(r["lectura_id"]), huella=r.get("huella"),
                                ya_aplicado=bool(r.get("ya_aplicado")), extra={"anterior": r.get("anterior")})

    def ejecutar_preventivo(self, operador_id: Optional[int], preventivo_id: str, item_id: str,
                            valor_medidor: Optional[float], taller: str = "",
                            observaciones: str = "") -> ResultadoFirmado:
        exigir_operador(operador_id)
        r = self._rpc_escritura("rpc_mantenimiento_preventivo_ejecutar", {
            "p_operador_id": operador_id, "p_preventivo_id": preventivo_id, "p_item_id": item_id,
            "p_valor_medidor": valor_medidor, "p_taller": taller.strip() or None,
            "p_observaciones": observaciones.strip() or None,
            "p_fecha_hora": datetime.now(TZ_CUARTEL).isoformat(), "p_cliente_id": str(uuid.uuid4()),
        }, "service preventivo")
        if r is None:
            return ResultadoFirmado(id="", huella=None, encolado=True)
        r = self._exigir_ok(r)
        return ResultadoFirmado(id=str(r["ejecucion_id"]), huella=r.get("huella"),
                                ya_aplicado=bool(r.get("ya_aplicado")))

    def guardar_preventivo(self, operador_id: Optional[int], rol: Optional[str], datos: Mapping[str, Any],
                           preventivo_id: Optional[str] = None) -> PlantillaPreventivo:
        exigir_admin(rol, operador_id)
        campos = ("titulo", "descripcion", "categoria", "item_id", "ubicacion_id", "medidor", "intervalo", "aviso_antes",
                  "intervalo_dias", "aviso_dias", "critica", "orden")
        limpio = {k: (v.strip() if isinstance(v, str) else v) for k, v in datos.items() if k in campos}
        r = self._exigir_ok(self._rpc("rpc_mantenimiento_preventivo_guardar", {
            "p_operador_id": operador_id, "p_id": preventivo_id, "p_datos": limpio}))
        return plantilla_preventivo_desde_fila(r["preventivo"])

    def desactivar_preventivo(self, operador_id: Optional[int], rol: Optional[str], preventivo_id: str) -> None:
        exigir_admin(rol, operador_id)
        self._exigir_ok(self._rpc("rpc_mantenimiento_preventivo_desactivar",
                                  {"p_operador_id": operador_id, "p_id": preventivo_id}))

    # -- Tareas por unidad desde / hacia CSV -------------------------------------------------

    def unidades_vigentes(self) -> list:
        """Las ubicaciones ACTIVAS del inventario: lo que el CSV llama «Unidad»."""
        from app.services.inventario_service import InventarioCliente
        from app.services.mantenimiento_csv import Unidad

        cliente = InventarioCliente(self._cred, self._http, self._timeout)
        return [Unidad(u.id, u.codigo, u.nombre) for u in cliente.listar_ubicaciones() if u.activo]

    def tareas_csv_actuales(self) -> List[Dict[str, Any]]:
        """Tareas y programadas activas con ID de CSV (para la plantilla y para prever altas / cambios)."""
        filtro = {"codigo_externo": "not.is.null", "activo": "is.true"}
        tareas = self._pedir("GET", "vw_mantenimiento_tareas", params={
            "select": "codigo_externo,ubicacion_id,frecuencia,frecuencia_etiqueta,plazo_dias,amarillo_dias,"
                      "prioridad,critica,bloque,ubicacion_detalle,titulo,descripcion,tiempo_estimado_min,vence_desde",
            "order": "codigo_externo.asc", **filtro}) or []
        preventivos = self._pedir("GET", "mantenimiento_preventivos", params={
            "select": "codigo_externo,ubicacion_id,frecuencia_etiqueta,intervalo_dias,aviso_dias,prioridad,critica,"
                      "bloque,ubicacion_detalle,titulo,descripcion,tiempo_estimado_min,vence_desde",
            "order": "codigo_externo.asc", **filtro}) or []
        return list(tareas) + list(preventivos)

    def plantilla_csv(self) -> bytes:
        """Plantilla para editar afuera: encabezados exactos, las tareas actuales con ID (o
        ejemplos) y las unidades vigentes. UTF-8 con BOM."""
        from app.services.mantenimiento_csv import generar_plantilla

        return generar_plantilla(self.unidades_vigentes(), self.tareas_csv_actuales())

    def importar_tareas_csv(self, operador_id: Optional[int], rol: Optional[str], plan) -> Any:
        """Alta / actualización por ID, todo o nada. Errores de filas: CsvInvalido con cada
        fila y las unidades vigentes (nada queda escrito)."""
        from app.services.mantenimiento_csv import CsvInvalido, ResultadoImportacionCsv

        exigir_admin(rol, operador_id)
        r = self._rpc("rpc_mantenimiento_importar_tareas", {
            "p_operador_id": operador_id,
            "p_filas": [f.datos() for f in plan.filas],
            "p_archivo": plan.archivo,
            "p_huella_archivo": plan.huella,
        })
        if isinstance(r, dict) and not r.get("ok") and r.get("motivo") == "FILA_INVALIDA":
            errores = [(e.get("fila") or 0, e.get("detalle") or "dato inválido") for e in r.get("errores") or []]
            if not errores:
                errores = [(r.get("fila") or 0, r.get("detalle") or "dato inválido")]
            raise CsvInvalido(errores + [(0, "No se importó nada.")],
                              [u.get("nombre") or "" for u in r.get("unidades_disponibles") or []],
                              [e["unidad"] for e in r.get("errores") or [] if e.get("unidad")])
        r = self._exigir_ok(r)
        return ResultadoImportacionCsv(
            importacion_id=r.get("importacion_id"), filas=int(r.get("filas") or len(plan.filas)),
            creadas=int(r.get("creadas") or 0), actualizadas=int(r.get("actualizadas") or 0),
            sin_cambios=int(r.get("sin_cambios") or 0), movidas=int(r.get("movidas") or 0),
            activos_unidad_creados=int(r.get("activos_unidad_creados") or 0))

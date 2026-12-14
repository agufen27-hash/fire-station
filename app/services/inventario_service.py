"""
Inventario del cuartel (ABM de activos) contra Supabase.

Jerarquía (supabase/migrations/20261203131607_inventario_jerarquia_auditoria.sql):
  Ubicación (Autobomba 1, código A1) > Sub-ubicación (Cajón N° 5) > Ítem con
  numeración correlativa automática (A1-01, A1-02...; un número nunca se
  reutiliza). Una ubicación tipo MOVIL tiene su propio activo VEHICULO con el
  código QR de la ubicación (A1): escanearlo abre el panel de la unidad.

Objetos de Supabase (supabase/migrations/*inventario*):
  * tabla  inventario_cuartel        SOLO LECTURA para la app (service_role)
  * vista  vw_inventario_cuartel     + quién creó / modificó + ubicación y sub-ubicación
  * vista  vw_inventario_ubicaciones ubicaciones con su vehículo y cantidades
  * vista  vw_inventario_auditoria   historial inalterable de cambios (quién, cuándo, antes/después)
  * rpc    rpc_inventario_guardar    alta (p_id null) o edición de un ítem
  * rpc    rpc_inventario_baja       baja lógica con motivo
  * rpc    rpc_inventario_ubicacion_guardar / _baja, rpc_inventario_sububicacion_guardar / _baja
  * rpc    rpc_inventario_importar   carga masiva desde Excel, todo o nada (app/services/inventario_importador.py)
  * vistas vw_inventario_control_estado / vw_inventario_controles / vw_inventario_novedades:
           controles de inventario que hacen los bomberos desde el celular. Un
           control NUNCA modifica el inventario: deja novedades para el ADMIN.

Permisos: escribir requiere rol ADMIN. Se controla en TRES lugares:
  1. la UI oculta los controles de gestión si el operador no es ADMIN,
  2. este servicio se niega antes de salir a la red (`exigir_admin`),
  3. la base vuelve a verificar que `p_operador_id` sea ADMIN y activo en
     personal_cloud (la tabla no acepta INSERT/UPDATE directos).
El rol de la nube es el del padrón sincronizado: si se nombra un ADMIN en
Configuración → Usuarios y Roles, hay que sincronizar el padrón.

Llamadas bloqueantes: la UI las corre en un TareaSupabase (QThread).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from app.core.roles import ROL_ADMIN, normalizar_rol
from app.services.libro_guardia_service import TZ_CUARTEL
from app.services.supabase_rest import ClienteSupabaseRest, SupabaseRechazo

if TYPE_CHECKING:  # pragma: no cover
    from app.services.inventario_importador import PlanImportacion, ResultadoImportacion

VISTA = "vw_inventario_cuartel"

CATEGORIAS = {
    "VEHICULO": "Vehículo",
    "HERRAMIENTA": "Herramienta",
    "PROTECCION_RESPIRATORIA": "Protección respiratoria (ERA)",
    "EPP": "EPP / Indumentaria",
    "COMUNICACIONES": "Comunicaciones",
    "RESCATE": "Rescate",
    "MEDICO": "Material médico",
    "EQUIPAMIENTO": "Equipamiento",
    "OTRO": "Otro",
}

ESTADO_OPERATIVO = "OPERATIVO"
ESTADO_EN_REPARACION = "EN_REPARACION"
ESTADO_FUERA_DE_SERVICIO = "FUERA_DE_SERVICIO"
ESTADOS = {
    ESTADO_OPERATIVO: "Operativo",
    ESTADO_EN_REPARACION: "En reparación",
    ESTADO_FUERA_DE_SERVICIO: "Fuera de servicio",
}

MOTIVOS = {
    "SIN_OPERADOR": "Identificate como operador (chip 👤 de la barra superior) con un usuario Administrador.",
    "OPERADOR_DESCONOCIDO":
        "Tu usuario no figura en la nube: sincronizá el padrón (Personal y Unidades → ☁️ Sincronizar a Cloud).",
    "OPERADOR_NO_ADMIN":
        "La nube no te reconoce como Administrador. Si te asignaron el rol hace poco, sincronizá el padrón "
        "(Personal y Unidades → ☁️ Sincronizar a Cloud).",
    "DATOS_INCOMPLETOS": "Faltan el nombre, la categoría o la ubicación.",
    "DATOS_INVALIDOS": "Algún dato no es válido (código: letras, números, guiones y puntos; máx. 40).",
    "CODIGO_QR_DUPLICADO": "Ya existe otro ítem con ese código QR.",
    "ITEM_INEXISTENTE_O_DADO_DE_BAJA": "El ítem ya no existe o fue dado de baja. Actualizá la lista.",
    "FALTA_MOTIVO_BAJA": "Indicá el motivo de la baja.",
    "UBICACION_INEXISTENTE": "La ubicación ya no existe o fue dada de baja. Actualizá la lista.",
    "SUBUBICACION_INEXISTENTE": "La sub-ubicación no existe, fue dada de baja o es de otra ubicación.",
    "UBICACION_DUPLICADA": "Ya existe una ubicación con ese código o ese nombre.",
    "SUBUBICACION_DUPLICADA": "Esa ubicación ya tiene una sub-ubicación con ese nombre.",
    "CODIGO_EN_USO": "El código de la ubicación ya numeró ítems: no se puede cambiar.",
    "TIPO_CON_VEHICULO": "La ubicación tiene su vehículo cargado: no puede dejar de ser un móvil.",
    "TIENE_ITEMS_ACTIVOS": "Todavía tiene ítems o sub-ubicaciones activas: movelos o dalos de baja primero.",
    "VEHICULO_NO_SE_MUEVE": "El vehículo de un móvil no cambia de ubicación.",
    "VEHICULO_BAJA_CON_UBICACION": "El vehículo de un móvil se da de baja junto con su ubicación.",
    "TIPO_INVALIDO": "Tipo de registro inválido.",
    "REGISTRO_INEXISTENTE": "El registro no existe.",
    "SIN_FILAS": "La planilla no tiene filas para importar.",
    "DEMASIADAS_FILAS": "La planilla supera las 5000 filas: dividila en varias importaciones.",
    "FILA_INVALIDA": "Una fila de la planilla no es válida: no se importó nada.",
}

CAMPOS_EDITABLES = ("codigo_qr", "nombre", "categoria", "ubicacion_id", "sububicacion_id", "cantidad", "estado",
                    "marca_modelo", "numero_serie", "observaciones", "conservar_codigo")

TIPOS_UBICACION = {"MOVIL": "Móvil (unidad)", "DEPOSITO": "Depósito / pañol", "OTRO": "Otro"}
FRECUENCIAS_CONTROL = {"DIARIA": "Diario", "SEMANAL": "Semanal", "MENSUAL": "Mensual"}
ESTADOS_CONTROL_ITEM = {"PRESENTE": "Presente", "FALTANTE": "Faltante", "DANADO": "Dañado"}
OPERACIONES_AUDITORIA = {"ALTA": "Alta", "MODIFICACION": "Modificación", "BAJA": "Baja"}
CAMPOS_AUDITORIA = {
    "codigo_qr": "Código", "nombre": "Nombre", "categoria": "Categoría", "ubicacion": "Ubicación",
    "estado": "Estado", "cantidad": "Cantidad", "marca_modelo": "Marca / modelo", "numero_serie": "N° de serie",
    "observaciones": "Observaciones", "activo": "Activo", "motivo_baja": "Motivo de baja",
    "numero_correlativo": "N° correlativo", "tipo": "Tipo", "frecuencia_control": "Control",
    "presion_nominal": "Presión nominal", "unidad_presion": "Unidad", "vencimiento_prueba_hidraulica": "Venc. PH",
    "ultima_prueba_hidraulica": "Última PH", "vida_util_hasta": "Vida útil", "motivo_estado": "Motivo del estado",
    # Importación masiva desde Excel (inventario_importaciones)
    "archivo": "Archivo Excel", "filas": "Filas", "ubicaciones_creadas": "Ubicaciones nuevas",
    "sububicaciones_creadas": "Sub-ubicaciones nuevas", "items_creados": "Ítems importados",
}
# Campos internos que no aportan al leer el historial.
_CAMPOS_AUDITORIA_OCULTOS = {"ubicacion_id", "sububicacion_id", "modificado_por_id", "creado_por_id", "fecha_baja",
                             "fuera_servicio_automatico", "id", "item_id", "fecha_alta", "created_at",
                             "ultimo_correlativo", "operador_id", "huella_archivo"}


class InventarioError(SupabaseRechazo):
    """Operación de inventario rechazada (permisos o datos)."""


def exigir_admin(rol: Optional[str], operador_id: Optional[int]) -> None:
    """Guarda del lado del cliente (la base vuelve a verificar)."""
    if operador_id is None:
        raise InventarioError(MOTIVOS["SIN_OPERADOR"])
    if normalizar_rol(rol) != ROL_ADMIN:
        raise InventarioError("Modificar el inventario requiere rol Administrador.")


def guardar_plantilla_importacion(ruta, operador_id: Optional[int], rol: Optional[str],
                                  ubicaciones: Any = ()) -> Any:
    """Plantilla Excel del importador masivo (plantilla_inventario_fire_station.xlsx).
    SOLO ADMIN, igual que la importación: un no administrador no la genera."""
    from app.services.inventario_importador import generar_plantilla

    exigir_admin(rol, operador_id)
    return generar_plantilla(ruta, ubicaciones)


def _fecha(texto: Optional[str]) -> Optional[datetime]:
    return datetime.fromisoformat(texto).astimezone(TZ_CUARTEL) if texto else None


@dataclass(frozen=True)
class ItemInventario:
    id: str
    codigo_qr: str
    nombre: str
    categoria: str
    ubicacion: str
    estado: str
    marca_modelo: Optional[str]
    numero_serie: Optional[str]
    observaciones: Optional[str]
    activo: bool
    motivo_baja: Optional[str]
    fecha_alta: Optional[datetime]
    updated_at: Optional[datetime]
    creado_por: Optional[str]
    modificado_por: Optional[str]
    fuera_servicio_automatico: bool = False   # puesto fuera de servicio por el motor de mantenimiento
    motivo_estado: Optional[str] = None
    ubicacion_id: Optional[str] = None
    sububicacion_id: Optional[str] = None
    numero_correlativo: Optional[int] = None
    cantidad: int = 1
    ubicacion_codigo: Optional[str] = None
    ubicacion_nombre: Optional[str] = None
    sububicacion_nombre: Optional[str] = None

    @property
    def categoria_legible(self) -> str:
        return CATEGORIAS.get(self.categoria, self.categoria.title())

    @property
    def estado_legible(self) -> str:
        return ESTADOS.get(self.estado, self.estado.title())

    @property
    def es_vehiculo_de_movil(self) -> bool:
        """El activo VEHICULO propio de una ubicación MOVIL (correlativo 0)."""
        return self.numero_correlativo == 0

    def datos(self) -> Dict[str, Any]:
        """Campos editables (para precargar el diálogo de edición)."""
        return {campo: getattr(self, campo, None) or "" for campo in CAMPOS_EDITABLES}


def item_desde_fila(fila: Dict[str, Any]) -> ItemInventario:
    return ItemInventario(
        id=str(fila["id"]),
        codigo_qr=fila.get("codigo_qr") or "",
        nombre=fila.get("nombre") or "",
        categoria=fila.get("categoria") or "OTRO",
        ubicacion=fila.get("ubicacion") or "",
        estado=fila.get("estado") or ESTADO_OPERATIVO,
        marca_modelo=fila.get("marca_modelo"),
        numero_serie=fila.get("numero_serie"),
        observaciones=fila.get("observaciones"),
        activo=bool(fila.get("activo", True)),
        motivo_baja=fila.get("motivo_baja"),
        fecha_alta=_fecha(fila.get("fecha_alta")),
        updated_at=_fecha(fila.get("updated_at")),
        creado_por=fila.get("creado_por"),
        modificado_por=fila.get("modificado_por"),
        fuera_servicio_automatico=bool(fila.get("fuera_servicio_automatico")),
        motivo_estado=fila.get("motivo_estado"),
        ubicacion_id=fila.get("ubicacion_id"),
        sububicacion_id=fila.get("sububicacion_id"),
        numero_correlativo=fila.get("numero_correlativo"),
        cantidad=int(fila.get("cantidad") or 1) if fila.get("cantidad") is not None else 1,
        ubicacion_codigo=fila.get("ubicacion_codigo"),
        ubicacion_nombre=fila.get("ubicacion_nombre"),
        sububicacion_nombre=fila.get("sububicacion_nombre"),
    )


# -----------------------------------------------------------------------------
# Jerarquía
# -----------------------------------------------------------------------------

@dataclass(frozen=True)
class Ubicacion:
    id: str
    codigo: str
    nombre: str
    tipo: str
    frecuencia_control: str
    orden: int
    activo: bool
    observaciones: Optional[str] = None
    motivo_baja: Optional[str] = None
    vehiculo_item_id: Optional[str] = None
    items_activos: int = 0
    sububicaciones_activas: int = 0
    ultimo_correlativo: int = 0

    @property
    def es_movil(self) -> bool:
        return self.tipo == "MOVIL"

    @property
    def tipo_legible(self) -> str:
        return TIPOS_UBICACION.get(self.tipo, self.tipo.title())

    @property
    def etiqueta(self) -> str:
        return f"{self.codigo} · {self.nombre}"


def ubicacion_desde_fila(fila: Dict[str, Any]) -> Ubicacion:
    return Ubicacion(
        id=str(fila["id"]), codigo=fila.get("codigo") or "", nombre=fila.get("nombre") or "",
        tipo=fila.get("tipo") or "OTRO", frecuencia_control=fila.get("frecuencia_control") or "SEMANAL",
        orden=int(fila.get("orden") or 100), activo=bool(fila.get("activo", True)),
        observaciones=fila.get("observaciones"), motivo_baja=fila.get("motivo_baja"),
        vehiculo_item_id=fila.get("vehiculo_item_id"), items_activos=int(fila.get("items_activos") or 0),
        sububicaciones_activas=int(fila.get("sububicaciones_activas") or 0),
        ultimo_correlativo=int(fila.get("ultimo_correlativo") or 0),
    )


@dataclass(frozen=True)
class Sububicacion:
    id: str
    ubicacion_id: str
    nombre: str
    orden: int
    activo: bool
    codigo: Optional[str] = None     # QR propio del cajón (A1-S01), lo asigna la base


def sububicacion_desde_fila(fila: Dict[str, Any]) -> Sububicacion:
    return Sububicacion(id=str(fila["id"]), ubicacion_id=str(fila["ubicacion_id"]), nombre=fila.get("nombre") or "",
                        orden=int(fila.get("orden") or 100), activo=bool(fila.get("activo", True)),
                        codigo=fila.get("codigo") or None)


@dataclass(frozen=True)
class Jerarquia:
    """Todo lo que necesita la página de Inventario, leído en una sola tarea."""
    ubicaciones: List[Ubicacion]
    sububicaciones: List[Sububicacion]
    items: List[ItemInventario]

    def subs_de(self, ubicacion_id: Optional[str]) -> List[Sububicacion]:
        return sorted((s for s in self.sububicaciones if s.ubicacion_id == ubicacion_id and s.activo),
                      key=lambda s: (s.orden, s.nombre.lower()))


@dataclass(frozen=True)
class EventoAuditoria:
    id: int
    tabla: str
    registro_id: str
    operacion: str
    fecha_hora: Optional[datetime]
    operador: Optional[str]
    operador_legajo: Optional[str]
    cambios: Dict[str, Any]
    huella: Optional[str]

    @property
    def operacion_legible(self) -> str:
        return OPERACIONES_AUDITORIA.get(self.operacion, self.operacion.title())

    def resumen(self) -> str:
        """'Ubicación: Autobomba 1 → Autobomba 2 · Cantidad: 1 → 3'."""
        partes = []
        for campo, valores in sorted(self.cambios.items()):
            if campo in _CAMPOS_AUDITORIA_OCULTOS or campo not in CAMPOS_AUDITORIA:
                continue
            antes, despues = (valores or {}).get("antes"), (valores or {}).get("despues")
            nombre = CAMPOS_AUDITORIA[campo]
            if self.operacion == "ALTA":
                if despues not in (None, ""):
                    partes.append(f"{nombre}: {despues}")
            else:
                partes.append(f"{nombre}: {'—' if antes in (None, '') else antes} → {'—' if despues in (None, '') else despues}")
        return " · ".join(partes) or "—"


def evento_desde_fila(fila: Dict[str, Any]) -> EventoAuditoria:
    return EventoAuditoria(
        id=int(fila["id"]), tabla=fila.get("tabla") or "", registro_id=str(fila.get("registro_id") or ""),
        operacion=fila.get("operacion") or "MODIFICACION", fecha_hora=_fecha(fila.get("fecha_hora")),
        operador=fila.get("operador"), operador_legajo=fila.get("operador_legajo"),
        cambios=dict(fila.get("cambios") or {}), huella=fila.get("huella"),
    )


# -----------------------------------------------------------------------------
# Controles de inventario (los hacen los bomberos desde el celular)
# -----------------------------------------------------------------------------

@dataclass(frozen=True)
class EstadoControl:
    ubicacion_id: str
    codigo: str
    nombre: str
    frecuencia_control: str
    estado: str                 # AL_DIA / POR_VENCER / PENDIENTE / VENCIDA
    semaforo: str               # VERDE / AMARILLO / ROJO
    dias_transcurridos: int
    ultimo_control: Optional[datetime]
    ultimo_resultado: Optional[str]
    ultimo_responsable: Optional[str]
    ultimos_faltantes: int
    ultimos_danados: int
    items_a_controlar: int


def estado_control_desde_fila(f: Dict[str, Any]) -> EstadoControl:
    return EstadoControl(
        ubicacion_id=str(f["ubicacion_id"]), codigo=f.get("codigo") or "", nombre=f.get("nombre") or "",
        frecuencia_control=f.get("frecuencia_control") or "SEMANAL", estado=f.get("estado") or "PENDIENTE",
        semaforo=f.get("semaforo") or "AMARILLO", dias_transcurridos=int(f.get("dias_transcurridos") or 0),
        ultimo_control=_fecha(f.get("ultimo_control")), ultimo_resultado=f.get("ultimo_resultado"),
        ultimo_responsable=f.get("ultimo_responsable"), ultimos_faltantes=int(f.get("ultimos_faltantes") or 0),
        ultimos_danados=int(f.get("ultimos_danados") or 0), items_a_controlar=int(f.get("items_a_controlar") or 0),
    )


@dataclass(frozen=True)
class ControlInventario:
    id: str
    ubicacion_id: str
    ubicacion: str
    fecha_hora: datetime
    registrado_at: Optional[datetime]
    resultado: str
    total_items: int
    presentes: int
    faltantes: int
    danados: int
    observaciones: Optional[str]
    origen: str
    firma_metodo: Optional[str]
    firma_legajo: Optional[str]
    firma_nombre: Optional[str]
    huella: Optional[str]


def control_desde_fila(f: Dict[str, Any]) -> ControlInventario:
    return ControlInventario(
        id=str(f["id"]), ubicacion_id=str(f["ubicacion_id"]),
        ubicacion=f"{f.get('ubicacion_codigo') or ''} · {f.get('ubicacion_nombre') or ''}".strip(" ·"),
        fecha_hora=_fecha(f["fecha_hora"]), registrado_at=_fecha(f.get("registrado_at")),
        resultado=f.get("resultado") or "COMPLETO", total_items=int(f.get("total_items") or 0),
        presentes=int(f.get("presentes") or 0), faltantes=int(f.get("faltantes") or 0),
        danados=int(f.get("danados") or 0), observaciones=f.get("observaciones"), origen=f.get("origen") or "",
        firma_metodo=f.get("firma_metodo"), firma_legajo=f.get("firma_legajo"), firma_nombre=f.get("firma_nombre"),
        huella=f.get("huella"),
    )


@dataclass(frozen=True)
class NovedadInventario:
    item_id: str
    codigo_qr: str
    nombre: str
    ubicacion: str
    estado: str                 # FALTANTE / DANADO
    observacion: Optional[str]
    fecha_hora: Optional[datetime]
    reportado_por: Optional[str]


def novedad_desde_fila(f: Dict[str, Any]) -> NovedadInventario:
    return NovedadInventario(
        item_id=str(f["item_id"]), codigo_qr=f.get("codigo_qr") or "", nombre=f.get("nombre") or "",
        ubicacion=f.get("ubicacion") or "", estado=f.get("estado") or "FALTANTE", observacion=f.get("observacion"),
        fecha_hora=_fecha(f.get("fecha_hora")), reportado_por=f.get("reportado_por"),
    )


def _limpiar(datos: Dict[str, Any], campos) -> Dict[str, Any]:
    """Textos sin espacios de más; números y booleanos tal cual."""
    return {k: (v.strip() if isinstance(v, str) else v) for k, v in datos.items() if k in campos}


class InventarioCliente(ClienteSupabaseRest):
    def _exigir_ok(self, resultado: Any) -> Dict[str, Any]:  # type: ignore[override]
        return ClienteSupabaseRest._exigir_ok(resultado, MOTIVOS, InventarioError)

    # -- Lectura (cualquier rol) ---------------------------------------------------

    def listar(self, incluir_bajas: bool = False) -> List[ItemInventario]:
        params = {"select": "*", "order": "ubicacion_orden.asc,ubicacion_codigo.asc,numero_correlativo.asc,nombre.asc",
                  "limit": "5000"}
        if not incluir_bajas:
            params["activo"] = "is.true"
        return [item_desde_fila(f) for f in self._pedir("GET", VISTA, params=params) or []]

    def listar_ubicaciones(self, incluir_bajas: bool = False) -> List[Ubicacion]:
        params = {"select": "*", "order": "orden.asc,codigo.asc"}
        if not incluir_bajas:
            params["activo"] = "is.true"
        return [ubicacion_desde_fila(f) for f in self._pedir("GET", "vw_inventario_ubicaciones", params=params) or []]

    def listar_sububicaciones(self, incluir_bajas: bool = False) -> List[Sububicacion]:
        # "*": incluye `codigo` (QR propio) cuando la base ya tiene la columna.
        params = {"select": "*", "order": "orden.asc,nombre.asc"}
        if not incluir_bajas:
            params["activo"] = "is.true"
        return [sububicacion_desde_fila(f) for f in self._pedir("GET", "inventario_sububicaciones", params=params) or []]

    def jerarquia(self, incluir_bajas: bool = False) -> Jerarquia:
        return Jerarquia(self.listar_ubicaciones(), self.listar_sububicaciones(), self.listar(incluir_bajas))

    def auditoria(self, registro_id: Optional[str] = None, limite: int = 300) -> List[EventoAuditoria]:
        params = {"select": "*", "order": "fecha_hora.desc,id.desc", "limit": str(limite)}
        if registro_id:
            params["registro_id"] = f"eq.{registro_id}"
        return [evento_desde_fila(f) for f in self._pedir("GET", "vw_inventario_auditoria", params=params) or []]

    def estado_controles(self) -> List[EstadoControl]:
        filas = self._pedir("GET", "vw_inventario_control_estado", params={"select": "*", "order": "orden.asc,codigo.asc"})
        return [estado_control_desde_fila(f) for f in filas or []]

    def controles(self, ubicacion_id: Optional[str] = None, limite: int = 200) -> List[ControlInventario]:
        params = {"select": "*", "order": "fecha_hora.desc", "limit": str(limite)}
        if ubicacion_id:
            params["ubicacion_id"] = f"eq.{ubicacion_id}"
        return [control_desde_fila(f) for f in self._pedir("GET", "vw_inventario_controles", params=params) or []]

    def detalle_control(self, control_id: str) -> List[Dict[str, Any]]:
        return self._pedir("GET", "inventario_control_items", params={
            "select": "codigo_qr,nombre,sububicacion,cantidad_esperada,estado,observacion",
            "control_id": f"eq.{control_id}", "order": "codigo_qr.asc"}) or []

    def novedades(self) -> List[NovedadInventario]:
        filas = self._pedir("GET", "vw_inventario_novedades", params={"select": "*", "order": "fecha_hora.desc"})
        return [novedad_desde_fila(f) for f in filas or []]

    def verificar_huella(self, tipo: str, registro_id: str) -> Dict[str, Any]:
        """¿El registro sigue íntegro? (recalcula su SHA-256 en la base)."""
        return self._exigir_ok(self._rpc("fs_verificar_huella", {"p_tipo": tipo, "p_id": str(registro_id)}))

    # -- Escritura (solo ADMIN) ------------------------------------------------------

    def guardar(self, operador_id: Optional[int], rol: Optional[str], datos: Dict[str, Any],
                item_id: Optional[str] = None) -> ItemInventario:
        """Alta (item_id None) o edición. Devuelve el ítem como quedó en la base.
        Sin `codigo_qr`, el alta toma el próximo correlativo de la ubicación."""
        exigir_admin(rol, operador_id)
        r = self._exigir_ok(self._rpc("rpc_inventario_guardar", {
            "p_operador_id": operador_id, "p_id": item_id, "p_datos": _limpiar(datos, CAMPOS_EDITABLES),
        }))
        return item_desde_fila(r["item"])

    def dar_de_baja(self, operador_id: Optional[int], rol: Optional[str], item_id: str, motivo: str) -> None:
        exigir_admin(rol, operador_id)
        self._exigir_ok(self._rpc("rpc_inventario_baja", {
            "p_operador_id": operador_id, "p_id": item_id, "p_motivo": motivo.strip(),
        }))

    def guardar_ubicacion(self, operador_id: Optional[int], rol: Optional[str], datos: Dict[str, Any],
                          ubicacion_id: Optional[str] = None) -> Ubicacion:
        """datos: codigo, nombre, tipo, frecuencia_control, orden, observaciones y,
        para un móvil, vehiculo = {nombre, marca_modelo, numero_serie}."""
        exigir_admin(rol, operador_id)
        campos = ("codigo", "nombre", "tipo", "frecuencia_control", "orden", "observaciones", "vehiculo")
        limpio = _limpiar(datos, campos)
        if isinstance(limpio.get("vehiculo"), dict):
            limpio["vehiculo"] = _limpiar(limpio["vehiculo"], ("nombre", "marca_modelo", "numero_serie"))
        r = self._exigir_ok(self._rpc("rpc_inventario_ubicacion_guardar", {
            "p_operador_id": operador_id, "p_id": ubicacion_id, "p_datos": limpio}))
        return ubicacion_desde_fila(r["ubicacion"])

    def baja_ubicacion(self, operador_id: Optional[int], rol: Optional[str], ubicacion_id: str, motivo: str) -> None:
        exigir_admin(rol, operador_id)
        self._exigir_ok(self._rpc("rpc_inventario_ubicacion_baja", {
            "p_operador_id": operador_id, "p_id": ubicacion_id, "p_motivo": motivo.strip()}))

    def guardar_sububicacion(self, operador_id: Optional[int], rol: Optional[str], datos: Dict[str, Any],
                             sububicacion_id: Optional[str] = None) -> Sububicacion:
        exigir_admin(rol, operador_id)
        r = self._exigir_ok(self._rpc("rpc_inventario_sububicacion_guardar", {
            "p_operador_id": operador_id, "p_id": sububicacion_id,
            "p_datos": _limpiar(datos, ("ubicacion_id", "nombre", "orden"))}))
        return sububicacion_desde_fila(r["sububicacion"])

    def baja_sububicacion(self, operador_id: Optional[int], rol: Optional[str], sububicacion_id: str,
                          motivo: str) -> None:
        exigir_admin(rol, operador_id)
        self._exigir_ok(self._rpc("rpc_inventario_sububicacion_baja", {
            "p_operador_id": operador_id, "p_id": sububicacion_id, "p_motivo": motivo.strip()}))

    def importar(self, operador_id: Optional[int], rol: Optional[str], plan: "PlanImportacion") -> "ResultadoImportacion":
        """Importación masiva desde Excel: todo o nada, en una transacción de la base.
        Si una fila falla levanta InventarioError con su número de fila y no queda nada escrito."""
        from app.services.inventario_importador import ResultadoImportacion

        exigir_admin(rol, operador_id)
        r = self._rpc("rpc_inventario_importar", {
            "p_operador_id": operador_id,
            "p_filas": [f.datos() for f in plan.filas],
            "p_ubicaciones": [u.datos() for u in plan.ubicaciones],
            "p_archivo": plan.archivo,
            "p_huella_archivo": plan.huella,
        })
        if isinstance(r, dict) and not r.get("ok") and r.get("motivo") == "FILA_INVALIDA":
            detalle = r.get("detalle") or "dato inválido"
            donde = f"Fila {r['fila']}: " if r.get("fila") else ""
            raise InventarioError(f"{donde}{detalle}. No se importó nada.")
        r = self._exigir_ok(r)
        return ResultadoImportacion(
            importacion_id=r.get("importacion_id"), ubicaciones_creadas=int(r.get("ubicaciones_creadas") or 0),
            sububicaciones_creadas=int(r.get("sububicaciones_creadas") or 0),
            items_creados=int(r.get("items_creados") or 0))

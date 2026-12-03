"""
Cilindros ERA (equipos de respiración autónoma) y su registro de recargas.

Un cilindro es un ítem del inventario (categoría PROTECCION_RESPIRATORIA, con
su código QR correlativo de la ubicación) + sus datos técnicos en
era_cilindros. Se identifica por QR o por su N° de serie (único entre los
cilindros activos).

Objetos de Supabase (supabase/migrations/20261203132057_mantenimiento_semaforos_preventivos_era.sql):
  * vw_era_cilindros          cilindro + estado de prueba hidráulica + última recarga
  * vw_era_recargas           historial de recargas (inmutable, firmado, con huella)
  * rpc_era_cilindro_guardar  alta / edición: SOLO ADMIN
  * rpc_era_recarga_registrar cualquier integrante activo (queda firmada)

Reglas de la recarga (las aplica la base; acá se anticipan para avisar antes):
  * presión nominal 2216 PSI por defecto; tubos de 300 bar en BAR.
  * presión final >= inicial y <= 110 % de la nominal (SOBREPRESION).
  * COMPLETA si llega al 90 % de la nominal; si no, PARCIAL (con aviso).
  * no se recarga un cilindro con prueba hidráulica o vida útil vencida, ni
    uno fuera de servicio.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Dict, List, Mapping, Optional

from app.core.roles import ROL_ADMIN, normalizar_rol
from app.services.libro_guardia_service import TZ_CUARTEL
from app.services.supabase_rest import ClienteSupabaseRest, SupabaseRechazo

PSI, BAR = "PSI", "BAR"
UNIDADES = {PSI: "PSI", BAR: "bar"}
NOMINAL_POR_DEFECTO = {PSI: 2216.0, BAR: 300.0}
RANGO_NOMINAL = {PSI: (1000.0, 6000.0), BAR: (100.0, 450.0)}
TOPE_SOBREPRESION = 1.10
UMBRAL_COMPLETA = 0.90
DIAS_AVISO_PH = 60

MATERIALES = {"ACERO": "Acero", "ALUMINIO": "Aluminio", "COMPUESTO": "Compuesto (fibra de carbono)"}
ESTADOS_PRUEBA = {"VIGENTE": "Vigente", "POR_VENCER": "Por vencer", "VENCIDA": "Vencida", "SIN_DATO": "Sin dato"}
TONO_PRUEBA = {"VIGENTE": "ok", "POR_VENCER": "alerta", "VENCIDA": "error", "SIN_DATO": "neutro"}
RESULTADOS = {"COMPLETA": "Completa", "PARCIAL": "Parcial"}

MOTIVOS = {
    "SIN_OPERADOR": "Identificate como operador (chip 👤 de la barra superior) para firmar la recarga.",
    "OPERADOR_DESCONOCIDO":
        "Tu usuario no figura (o está inactivo) en la nube: sincronizá el padrón "
        "(Personal y Unidades → ☁️ Sincronizar a Cloud).",
    "OPERADOR_NO_ADMIN":
        "La nube no te reconoce como Administrador. Si te asignaron el rol hace poco, sincronizá el padrón.",
    "FALTA_NUMERO_SERIE": "El N° de serie del cilindro es obligatorio (es su identificación única).",
    "SERIE_DUPLICADA": "Ya hay otro cilindro activo con ese N° de serie.",
    "NO_ES_CILINDRO_ERA": "Ese ítem no es un cilindro ERA.",
    "CILINDRO_INEXISTENTE": "El cilindro no existe o fue dado de baja.",
    "CILINDRO_FUERA_DE_SERVICIO": "El cilindro no está OPERATIVO (fuera de servicio o en reparación): "
                                  "no se puede recargar.",
    "PRUEBA_HIDRAULICA_VENCIDA": "La prueba hidráulica está VENCIDA: no se puede recargar el cilindro.",
    "VIDA_UTIL_VENCIDA": "El cilindro superó su vida útil: no se puede recargar.",
    "PRESIONES_INVALIDAS": "Las presiones no son válidas.",
    "PRESION_FINAL_MENOR": "La presión final no puede ser menor que la inicial.",
    "SOBREPRESION": "La presión final supera el 110 % de la nominal: revisá la lectura del manómetro.",
    "FECHA_FUERA_DE_RANGO": "La fecha y hora del registro no es válida (¿el reloj de la PC está bien?).",
    "ORIGEN_INVALIDO": "Origen del registro inválido.",
    "UBICACION_INEXISTENTE": "La ubicación ya no existe o fue dada de baja.",
    "SUBUBICACION_INEXISTENTE": "La sub-ubicación no existe, fue dada de baja o es de otra ubicación.",
    "DATOS_INCOMPLETOS": "Falta la ubicación del cilindro.",
    "DATOS_INVALIDOS": "Algún dato no es válido (presión nominal fuera de rango o fechas incoherentes).",
    "ITEM_INEXISTENTE_O_DADO_DE_BAJA": "El cilindro ya no existe o fue dado de baja. Actualizá la lista.",
}


AVISOS = {
    "SIN_DATO_PRUEBA_HIDRAULICA": "El cilindro no tiene cargado el vencimiento de la prueba hidráulica.",
    "PRUEBA_HIDRAULICA_POR_VENCER": f"La prueba hidráulica vence en {DIAS_AVISO_PH} días o menos.",
    "CARGA_PARCIAL": "Carga parcial (menos del 90 % de la nominal).",
}


def aviso_legible(codigo: str) -> str:
    return AVISOS.get(codigo, codigo.replace("_", " ").capitalize())


class EraError(SupabaseRechazo):
    """Operación sobre cilindros ERA rechazada (permisos o datos)."""


def _fecha(texto: Optional[str]) -> Optional[datetime]:
    return datetime.fromisoformat(texto).astimezone(TZ_CUARTEL) if texto else None


def _dia(texto: Optional[str]) -> Optional[date]:
    return date.fromisoformat(texto[:10]) if texto else None


def _float(v: Any) -> Optional[float]:
    return None if v is None else float(v)


def formatear_presion(valor: Optional[float], unidad: str) -> str:
    if valor is None:
        return "—"
    texto = f"{valor:,.1f}".replace(",", "_").replace(".", ",").replace("_", ".")
    texto = texto[:-2] if texto.endswith(",0") else texto
    return f"{texto} {UNIDADES.get(unidad, unidad)}"


# =============================================================================
# Modelos
# =============================================================================

@dataclass(frozen=True)
class Cilindro:
    item_id: str
    codigo_qr: str
    nombre: str
    numero_serie: str
    marca_modelo: Optional[str]
    estado: str
    activo: bool
    ubicacion: str
    ubicacion_id: Optional[str]
    sububicacion_id: Optional[str]
    observaciones: Optional[str]
    presion_nominal: float
    unidad_presion: str
    capacidad_litros: Optional[float]
    material: Optional[str]
    fecha_fabricacion: Optional[date]
    ultima_prueba_hidraulica: Optional[date]
    vencimiento_prueba_hidraulica: Optional[date]
    vida_util_hasta: Optional[date]
    estado_prueba: str
    vida_util_vencida: bool
    ultima_recarga: Optional[datetime]
    ultima_presion_final: Optional[float]
    ultimo_porcentaje: Optional[float]
    ultima_recarga_por: Optional[str]
    recargas: int
    motivo_estado: Optional[str] = None

    @property
    def nominal_legible(self) -> str:
        return formatear_presion(self.presion_nominal, self.unidad_presion)

    @property
    def bloqueo_recarga(self) -> Optional[str]:
        """Motivo por el que la base va a rechazar una recarga (o None)."""
        if not self.activo:
            return MOTIVOS["CILINDRO_INEXISTENTE"]
        if self.estado_prueba == "VENCIDA":
            return MOTIVOS["PRUEBA_HIDRAULICA_VENCIDA"]
        if self.vida_util_vencida:
            return MOTIVOS["VIDA_UTIL_VENCIDA"]
        if self.estado != "OPERATIVO":
            return MOTIVOS["CILINDRO_FUERA_DE_SERVICIO"] + (f" ({self.motivo_estado})" if self.motivo_estado else "")
        return None


def cilindro_desde_fila(f: Mapping[str, Any]) -> Cilindro:
    unidad = f.get("unidad_presion") or PSI
    return Cilindro(
        item_id=str(f["item_id"]), codigo_qr=f.get("codigo_qr") or "", nombre=f.get("nombre") or "",
        numero_serie=f.get("numero_serie") or "", marca_modelo=f.get("marca_modelo"),
        estado=f.get("estado") or "OPERATIVO", activo=bool(f.get("activo", True)), ubicacion=f.get("ubicacion") or "",
        ubicacion_id=f.get("ubicacion_id"), sububicacion_id=f.get("sububicacion_id"),
        observaciones=f.get("observaciones"),
        presion_nominal=float(f.get("presion_nominal") or NOMINAL_POR_DEFECTO[unidad]), unidad_presion=unidad,
        capacidad_litros=_float(f.get("capacidad_litros")), material=f.get("material"),
        fecha_fabricacion=_dia(f.get("fecha_fabricacion")),
        ultima_prueba_hidraulica=_dia(f.get("ultima_prueba_hidraulica")),
        vencimiento_prueba_hidraulica=_dia(f.get("vencimiento_prueba_hidraulica")),
        vida_util_hasta=_dia(f.get("vida_util_hasta")), estado_prueba=f.get("estado_prueba") or "SIN_DATO",
        vida_util_vencida=bool(f.get("vida_util_vencida")), ultima_recarga=_fecha(f.get("ultima_recarga")),
        ultima_presion_final=_float(f.get("ultima_presion_final")),
        ultimo_porcentaje=_float(f.get("ultimo_porcentaje")), ultima_recarga_por=f.get("ultima_recarga_por"),
        recargas=int(f.get("recargas") or 0), motivo_estado=f.get("motivo_estado"),
    )


@dataclass(frozen=True)
class Recarga:
    id: str
    item_id: str
    codigo_qr: str
    numero_serie: str
    fecha_hora: datetime
    registrado_at: Optional[datetime]
    presion_inicial: float
    presion_final: float
    unidad_presion: str
    presion_nominal: float
    porcentaje_carga: float
    resultado: str
    compresor: Optional[str]
    observaciones: Optional[str]
    origen: str
    firma_metodo: Optional[str]
    firma_legajo: Optional[str]
    firma_nombre: Optional[str]
    huella: Optional[str]

    @property
    def firma(self) -> str:
        return " · ".join(filter(None, (self.firma_nombre, f"Leg. {self.firma_legajo}" if self.firma_legajo else None)))


def recarga_desde_fila(f: Mapping[str, Any]) -> Recarga:
    return Recarga(
        id=str(f["id"]), item_id=str(f["item_id"]), codigo_qr=f.get("codigo_qr") or "",
        numero_serie=f.get("numero_serie") or "", fecha_hora=_fecha(f["fecha_hora"]),
        registrado_at=_fecha(f.get("registrado_at")), presion_inicial=float(f["presion_inicial"]),
        presion_final=float(f["presion_final"]), unidad_presion=f.get("unidad_presion") or PSI,
        presion_nominal=float(f.get("presion_nominal") or 0), porcentaje_carga=float(f.get("porcentaje_carga") or 0),
        resultado=f.get("resultado") or "COMPLETA", compresor=f.get("compresor"), observaciones=f.get("observaciones"),
        origen=f.get("origen") or "", firma_metodo=f.get("firma_metodo"), firma_legajo=f.get("firma_legajo"),
        firma_nombre=f.get("firma_nombre"), huella=f.get("huella"),
    )


@dataclass(frozen=True)
class ResultadoRecarga:
    recarga_id: str
    resultado: str              # COMPLETA / PARCIAL
    porcentaje_carga: float
    huella: Optional[str]
    avisos: List[str] = field(default_factory=list)
    ya_aplicado: bool = False
    encolado: bool = False


@dataclass(frozen=True)
class PrevisionRecarga:
    """Lo que la UI muestra mientras se escriben las presiones."""
    porcentaje: float
    resultado: Optional[str]    # COMPLETA / PARCIAL, o None si hay error
    error: Optional[str]
    avisos: List[str]


def prever_recarga(presion_inicial: Optional[float], presion_final: Optional[float],
                   nominal: float, unidad: str = PSI) -> PrevisionRecarga:
    """Misma regla que rpc_era_recarga_registrar (salvo vencimientos y estado)."""
    if presion_inicial is None or presion_final is None or presion_inicial < 0 or presion_final < 0 or nominal <= 0:
        return PrevisionRecarga(0.0, None, MOTIVOS["PRESIONES_INVALIDAS"], [])
    porcentaje = round(presion_final * 100.0 / nominal, 1)
    if presion_final < presion_inicial:
        return PrevisionRecarga(porcentaje, None, MOTIVOS["PRESION_FINAL_MENOR"], [])
    if presion_final > nominal * TOPE_SOBREPRESION:
        tope = formatear_presion(round(nominal * TOPE_SOBREPRESION, 1), unidad)
        return PrevisionRecarga(porcentaje, None, f"{MOTIVOS['SOBREPRESION']} (máx. {tope})", [])
    avisos = []
    if presion_final < nominal * UMBRAL_COMPLETA:
        avisos.append(f"Carga parcial: {porcentaje:.0f} % de la nominal (completa desde el "
                      f"{UMBRAL_COMPLETA * 100:.0f} %).")
    elif presion_final > nominal:
        avisos.append(f"Por encima de la nominal ({porcentaje:.0f} %): verificá la temperatura del cilindro.")
    return PrevisionRecarga(porcentaje, "COMPLETA" if presion_final >= nominal * UMBRAL_COMPLETA else "PARCIAL",
                            None, avisos)


def exigir_operador(operador_id: Optional[int]) -> None:
    if operador_id is None:
        raise EraError(MOTIVOS["SIN_OPERADOR"])


def exigir_admin(rol: Optional[str], operador_id: Optional[int]) -> None:
    if operador_id is None or normalizar_rol(rol) != ROL_ADMIN:
        raise EraError("Dar de alta o editar cilindros requiere rol Administrador. "
                       "Identificate como operador desde el chip 👤 de la barra superior.")


def validar_datos_cilindro(datos: Mapping[str, Any]) -> Optional[str]:
    """Validación local antes de llamar a la base (mismas reglas)."""
    if not str(datos.get("numero_serie") or "").strip():
        return MOTIVOS["FALTA_NUMERO_SERIE"]
    if not datos.get("ubicacion_id") and not datos.get("sububicacion_id"):
        return MOTIVOS["DATOS_INCOMPLETOS"]
    unidad = datos.get("unidad_presion") or PSI
    if unidad not in RANGO_NOMINAL:
        return MOTIVOS["DATOS_INVALIDOS"]
    nominal = datos.get("presion_nominal")
    if nominal not in (None, ""):
        minimo, maximo = RANGO_NOMINAL[unidad]
        if not minimo <= float(nominal) <= maximo:
            return (f"Presión nominal fuera de rango para {UNIDADES[unidad]} "
                    f"({formatear_presion(minimo, unidad)} a {formatear_presion(maximo, unidad)}).")
    ultima, vence = datos.get("ultima_prueba_hidraulica"), datos.get("vencimiento_prueba_hidraulica")
    if ultima and vence and str(vence) <= str(ultima):
        return "El vencimiento de la prueba hidráulica tiene que ser posterior a la última prueba."
    return None


# =============================================================================
# Cliente
# =============================================================================

CAMPOS_CILINDRO = ("nombre", "ubicacion_id", "sububicacion_id", "numero_serie", "marca_modelo", "estado",
                   "observaciones", "codigo_qr", "conservar_codigo", "presion_nominal", "unidad_presion",
                   "capacidad_litros", "material", "fecha_fabricacion", "ultima_prueba_hidraulica",
                   "vencimiento_prueba_hidraulica", "vida_util_hasta")


class EraCliente(ClienteSupabaseRest):
    def _exigir_ok(self, resultado: Any) -> Dict[str, Any]:  # type: ignore[override]
        return ClienteSupabaseRest._exigir_ok(resultado, MOTIVOS, EraError)

    # -- Lecturas ------------------------------------------------------------------

    def cilindros(self, incluir_bajas: bool = False) -> List[Cilindro]:
        params = {"select": "*", "order": "codigo_qr.asc"}
        if not incluir_bajas:
            params["activo"] = "is.true"
        return [cilindro_desde_fila(f) for f in self._pedir("GET", "vw_era_cilindros", params=params) or []]

    def buscar(self, codigo_o_serie: str) -> Cilindro:
        """Por código QR (A1-07) o por N° de serie, exactos."""
        texto = codigo_o_serie.strip().upper()
        if not texto:
            raise EraError("Escaneá el QR o escribí el N° de serie del cilindro.")
        for campo in ("codigo_qr", "numero_serie"):
            filas = self._pedir("GET", "vw_era_cilindros", params={
                "select": "*", campo: f"eq.{texto}", "activo": "is.true", "limit": "1"}) or []
            if filas:
                return cilindro_desde_fila(filas[0])
        raise EraError(f"No hay ningún cilindro ERA activo con el código o N° de serie {texto}.")

    def recargas(self, item_id: Optional[str] = None, limite: int = 300) -> List[Recarga]:
        params = {"select": "*", "order": "fecha_hora.desc", "limit": str(limite)}
        if item_id:
            params["item_id"] = f"eq.{item_id}"
        return [recarga_desde_fila(f) for f in self._pedir("GET", "vw_era_recargas", params=params) or []]

    # -- Escrituras --------------------------------------------------------------------

    def guardar_cilindro(self, operador_id: Optional[int], rol: Optional[str], datos: Mapping[str, Any],
                         item_id: Optional[str] = None) -> Cilindro:
        exigir_admin(rol, operador_id)
        limpio = {k: (v.strip() if isinstance(v, str) else v) for k, v in datos.items() if k in CAMPOS_CILINDRO}
        limpio = {k: v for k, v in limpio.items() if v not in ("", None) or k == "codigo_qr"}
        error = validar_datos_cilindro(limpio)
        if error:
            raise EraError(error)
        r = self._exigir_ok(self._rpc("rpc_era_cilindro_guardar", {
            "p_operador_id": operador_id, "p_item_id": item_id, "p_datos": limpio}))
        item, cil = r.get("item") or {}, r.get("cilindro") or {}
        return cilindro_desde_fila({**item, **cil, "item_id": cil.get("item_id") or item.get("id"),
                                    "estado_prueba": "SIN_DATO"})

    def registrar_recarga(self, operador_id: Optional[int], item_id: str, presion_inicial: float,
                          presion_final: float, compresor: str = "", observaciones: str = "",
                          cilindro: Optional[Cilindro] = None) -> ResultadoRecarga:
        """Firma una recarga. Con `cilindro` se validan antes los bloqueos para
        no encolar (sin red) algo que la base va a rechazar."""
        exigir_operador(operador_id)
        if cilindro is not None:
            bloqueo = cilindro.bloqueo_recarga
            if bloqueo:
                raise EraError(bloqueo)
            prev = prever_recarga(presion_inicial, presion_final, cilindro.presion_nominal, cilindro.unidad_presion)
            if prev.error:
                raise EraError(prev.error)
        elif presion_final < presion_inicial:
            raise EraError(MOTIVOS["PRESION_FINAL_MENOR"])
        r = self._rpc_escritura("rpc_era_recarga_registrar", {
            "p_operador_id": operador_id, "p_item_id": item_id, "p_presion_inicial": presion_inicial,
            "p_presion_final": presion_final, "p_compresor": compresor.strip() or None,
            "p_observaciones": observaciones.strip() or None,
            "p_fecha_hora": datetime.now(TZ_CUARTEL).isoformat(),   # hora real aunque se envíe después
            "p_cliente_id": str(uuid.uuid4()),
        }, "recarga de cilindro ERA")
        if r is None:
            prev = (prever_recarga(presion_inicial, presion_final, cilindro.presion_nominal, cilindro.unidad_presion)
                    if cilindro else None)
            return ResultadoRecarga(recarga_id="", resultado=(prev.resultado if prev else None) or "",
                                    porcentaje_carga=prev.porcentaje if prev else 0.0, huella=None, encolado=True)
        r = self._exigir_ok(r)
        return ResultadoRecarga(recarga_id=str(r["recarga_id"]), resultado=r.get("resultado") or "",
                                porcentaje_carga=float(r.get("porcentaje_carga") or 0), huella=r.get("huella"),
                                avisos=[aviso_legible(a) for a in r.get("avisos") or []], ya_aplicado=bool(r.get("ya_aplicado")))

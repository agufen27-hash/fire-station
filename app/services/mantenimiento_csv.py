"""
Tareas de mantenimiento desde / hacia CSV (formato Tareas_Mantenimiento_FireStation.csv).

Columnas (exactas, en este orden):

  ID                          único por tarea: M250-S-01, CIS-A-05
  Unidad                      una ubicación VIGENTE del inventario: "MAN TGM-250", "Cuartel Central – Depósito"
  Frecuencia                  Diaria | Semanal | Mensual | Programada – Anual / Semestral / Trimestral / 5 años / ...
  Plazo (días)                entero > 0 (7, 30, 90, 180, 365, 1825)
  Prioridad                   Crítica | Alta | Media
  Amarillo (días antes)       entero >= 0 y menor que el plazo
  Bloque                      "1. Vehículo", "3. ERA"...
  Ubicación                   "Cabina", "Motor"...
  Tarea                       obligatoria (máx. 120 caracteres)
  Cómo se hace / criterio OK  instrucción
  Tiempo est. (min)           entero >= 0, opcional
  Vence desde                 Última realización | Fecha de certificado/sello

Archivo UTF-8 con o sin BOM; separador "," o ";" (se detecta por el encabezado).
Las filas cuyo ID empieza con "#" son comentarios (la plantilla los usa para
listar las unidades vigentes y los valores admitidos) y las vacías se ignoran.

Flujo de importación (SOLO ADMIN, todo o nada):
  1. `leer_csv` valida TODAS las filas en la PC contra las unidades vigentes y
     junta cada error con su número de fila (`CsvInvalido`): si hay alguno no
     se manda nada.
  2. `MantenimientoCliente.importar_tareas_csv` manda el plan a
     `rpc_mantenimiento_importar_tareas`, que vuelve a validar y escribe todo
     en UNA transacción, actualizando por ID (mismo id interno = historial y
     semáforos intactos) y dejando la carga en la auditoría.

`normalizar_unidad` es la misma regla que `public.fs_normalizar_unidad` en la base.
"""

from __future__ import annotations

import csv
import difflib
import hashlib
import io
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

COLUMNAS = (
    "ID", "Unidad", "Frecuencia", "Plazo (días)", "Prioridad", "Amarillo (días antes)", "Bloque", "Ubicación",
    "Tarea", "Cómo se hace / criterio OK", "Tiempo est. (min)", "Vence desde",
)
SEPARADORES = (",", ";")
SEPARADOR_PLANTILLA = ";"   # Excel en español (Argentina) abre ";" en columnas; el importador acepta ambos
MAX_FILAS = 5000
MAX_ERRORES_MOSTRADOS = 20
LARGO_TITULO, LARGO_BLOQUE, LARGO_UBICACION, LARGO_FRECUENCIA = 120, 80, 120, 60

RE_ID = re.compile(r"[A-Z0-9][A-Z0-9._-]{0,39}")
_GUIONES = dict.fromkeys(map(ord, "‐‑‒–—―−"), "-")
_GUIONES[0xA0] = " "

FRECUENCIAS_FIJAS = {"diaria": "DIARIA", "semanal": "SEMANAL", "mensual": "MENSUAL"}
PRIORIDADES = {"critica": "CRITICA", "alta": "ALTA", "media": "MEDIA"}
PRIORIDADES_CSV = {"CRITICA": "Crítica", "ALTA": "Alta", "MEDIA": "Media"}
VENCE_DESDE = {"ultima realizacion": "ULTIMA_REALIZACION", "fecha de certificado/sello": "FECHA_CERTIFICADO",
               "fecha de certificado": "FECHA_CERTIFICADO", "fecha de sello": "FECHA_CERTIFICADO"}
VENCE_DESDE_CSV = {"ULTIMA_REALIZACION": "Última realización", "FECHA_CERTIFICADO": "Fecha de certificado/sello"}
FRECUENCIAS_CSV = {"DIARIA": "Diaria", "SEMANAL": "Semanal", "MENSUAL": "Mensual"}
EJEMPLOS_FRECUENCIA = ("Semanal, Mensual, Diaria, Programada – Anual, Programada – Semestral, "
                       "Programada – Trimestral, Programada – 5 años")


# =============================================================================
# Normalización
# =============================================================================

def normalizar_unidad(texto: Optional[str]) -> str:
    """Igual que public.fs_normalizar_unidad: guiones largos = "-", sin espacios alrededor
    del guion, espacios colapsados, minúsculas. Los acentos se respetan."""
    t = (texto or "").translate(_GUIONES).strip()
    t = re.sub(r"\s*-\s*", "-", t)
    return re.sub(r"\s+", " ", t).lower()


def _sin_tildes(texto: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", texto) if unicodedata.category(c) != "Mn")


def _clave(texto: Optional[str]) -> str:
    """Para valores de catálogo: sin tildes, minúsculas, guiones y espacios normalizados."""
    return _sin_tildes(normalizar_unidad(texto))


def _texto(valor: Any) -> str:
    return "" if valor is None else str(valor).strip()


# =============================================================================
# Modelos
# =============================================================================

@dataclass(frozen=True)
class Unidad:
    """Una ubicación vigente del inventario (lo que el CSV llama Unidad)."""
    id: str
    codigo: str
    nombre: str


class CsvInvalido(ValueError):
    """El CSV no se puede importar. `errores`: [(fila, mensaje)]; fila 0 = el archivo entero.
    `unidades_disponibles`: nombres de las unidades vigentes (para corregir la columna Unidad)."""

    def __init__(self, errores: Sequence[tuple], unidades_disponibles: Sequence[str] = (),
                 unidades_invalidas: Sequence[str] = ()) -> None:
        self.errores = list(errores)
        self.unidades_disponibles = list(unidades_disponibles)
        self.unidades_invalidas = list(dict.fromkeys(unidades_invalidas))
        super().__init__(self.texto())

    def texto(self, limite: int = MAX_ERRORES_MOSTRADOS) -> str:
        lineas = [(f"Fila {f}: {m}" if f else m) for f, m in self.errores[:limite]]
        if len(self.errores) > limite:
            lineas.append(f"… y {len(self.errores) - limite} error(es) más.")
        if self.unidades_invalidas:
            lineas.append("")
            lineas.append("Unidades que no existen o no están vigentes: " + ", ".join(self.unidades_invalidas))
            lineas.append("Unidades vigentes: " + (", ".join(self.unidades_disponibles) or
                                                  "(ninguna: cargá primero el inventario)"))
        return "\n".join(lineas)


@dataclass(frozen=True)
class FilaTareaCsv:
    fila: int
    codigo: str
    unidad: str                 # nombre vigente de la unidad (el del sistema)
    ubicacion_id: str
    frecuencia: str             # DIARIA | SEMANAL | MENSUAL | PROGRAMADA
    frecuencia_etiqueta: str    # como vino en el CSV ("Programada – Anual")
    plazo_dias: int
    prioridad: str              # CRITICA | ALTA | MEDIA
    amarillo_dias: int
    bloque: str
    ubicacion_detalle: str
    titulo: str
    descripcion: str
    tiempo_estimado_min: Optional[int]
    vence_desde: str            # ULTIMA_REALIZACION | FECHA_CERTIFICADO

    @property
    def programada(self) -> bool:
        return self.frecuencia == "PROGRAMADA"

    def datos(self) -> Dict[str, Any]:
        """Lo que recibe rpc_mantenimiento_importar_tareas."""
        return {
            "fila": self.fila, "codigo": self.codigo, "unidad": self.unidad, "frecuencia": self.frecuencia,
            "frecuencia_etiqueta": self.frecuencia_etiqueta, "plazo_dias": self.plazo_dias,
            "prioridad": self.prioridad, "amarillo_dias": self.amarillo_dias, "bloque": self.bloque,
            "ubicacion_detalle": self.ubicacion_detalle, "titulo": self.titulo, "descripcion": self.descripcion,
            "tiempo_estimado_min": self.tiempo_estimado_min, "vence_desde": self.vence_desde,
        }


@dataclass
class PlanCsv:
    archivo: str
    huella: str
    separador: str
    filas: List[FilaTareaCsv] = field(default_factory=list)

    def por_unidad(self) -> Dict[str, int]:
        cuenta: Dict[str, int] = {}
        for f in self.filas:
            cuenta[f.unidad] = cuenta.get(f.unidad, 0) + 1
        return cuenta

    def nuevas_y_existentes(self, codigos_existentes: Iterable[str]) -> tuple:
        existentes = {c.upper() for c in codigos_existentes}
        nuevas = sum(1 for f in self.filas if f.codigo not in existentes)
        return nuevas, len(self.filas) - nuevas


@dataclass(frozen=True)
class ResultadoImportacionCsv:
    importacion_id: Optional[str]
    filas: int
    creadas: int
    actualizadas: int
    sin_cambios: int
    movidas: int
    activos_unidad_creados: int

    def texto(self) -> str:
        partes = [f"{self.filas} fila(s) procesadas:",
                  f"• {self.creadas} tarea(s) nuevas",
                  f"• {self.actualizadas} actualizada(s)",
                  f"• {self.sin_cambios} sin cambios"]
        if self.movidas:
            partes.append(f"• {self.movidas} cambiaron de checklist a programada (o al revés): "
                          "la anterior quedó desactivada con su historial")
        if self.activos_unidad_creados:
            partes.append(f"• {self.activos_unidad_creados} unidad(es) sin activo propio (depósito / cuartel) "
                          "recibieron uno para que sus tareas entren al semáforo")
        partes.append("\nEl historial de revisiones y services se conserva.")
        return "\n".join(partes)


# =============================================================================
# Lectura y validación
# =============================================================================

def huella_bytes(contenido: bytes) -> str:
    return hashlib.sha256(contenido).hexdigest()


def decodificar(contenido: bytes) -> str:
    """UTF-8 con o sin BOM. Otro encoding (ANSI de Excel) se rechaza con un mensaje claro."""
    try:
        return contenido.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise CsvInvalido([(0, "El archivo no está en UTF-8 (¿se guardó como «CSV» común desde Excel?). "
                               "Guardalo como «CSV UTF-8 (delimitado por comas)» y volvé a importarlo.")]) from e


def _encabezado(celdas: Sequence[str]) -> List[str]:
    return [_texto(c) for c in celdas]


def detectar_separador(texto: str) -> str:
    """El separador cuyo encabezado da exactamente las 12 columnas. Si ninguno, error claro."""
    primera = next(iter(texto.splitlines()), "")
    if not primera.strip():
        raise CsvInvalido([(0, "El archivo está vacío.")])
    candidatos = []
    for sep in SEPARADORES:
        celdas = _encabezado(next(csv.reader([primera], delimiter=sep)))
        if tuple(celdas) == COLUMNAS:
            return sep
        candidatos.append((sum(1 for c in celdas if c in COLUMNAS), sep, celdas))
    _, sep, celdas = max(candidatos)
    faltan = [c for c in COLUMNAS if c not in celdas]
    sobran = [c for c in celdas if c and c not in COLUMNAS]
    detalle = ["Los encabezados no coinciden con el formato de tareas de mantenimiento."]
    if len(celdas) <= 1:
        detalle.append("No se reconoció el separador: tiene que ser coma (,) o punto y coma (;).")
    if faltan:
        detalle.append("Faltan: " + ", ".join(faltan) + ".")
    if sobran:
        detalle.append("No reconocidas: " + ", ".join(sobran) + ".")
    if not faltan and not sobran:
        detalle.append("Las columnas están en otro orden.")
    detalle.append("Esperados (en este orden): " + " | ".join(COLUMNAS))
    raise CsvInvalido([(0, " ".join(detalle))])


def _entero(valor: str, campo: str, minimo: int, opcional: bool = False) -> tuple:
    """(valor, error)."""
    v = valor.strip()
    if not v:
        return (None, None) if opcional else (None, f"falta {campo}")
    v = v.replace(",", ".")
    try:
        numero = float(v)
    except ValueError:
        return None, f"{campo} no es un número ({valor})"
    if not numero.is_integer():
        return None, f"{campo} tiene que ser un número entero ({valor})"
    numero = int(numero)
    if numero < minimo:
        return None, f"{campo} tiene que ser {'positivo' if minimo == 1 else f'mayor o igual a {minimo}'} ({valor})"
    return numero, None


def frecuencia_desde_csv(valor: str) -> tuple:
    """(codigo, etiqueta) o (None, None). "Programada – X" -> PROGRAMADA (la etiqueta se conserva)."""
    clave = _clave(valor)
    if clave in FRECUENCIAS_FIJAS:
        return FRECUENCIAS_FIJAS[clave], FRECUENCIAS_CSV[FRECUENCIAS_FIJAS[clave]]
    m = re.fullmatch(r"\s*programada\s*[-\s]\s*(.*?)\s*", valor.translate(_GUIONES), re.IGNORECASE)
    if m and m.group(1).strip(" -"):
        return "PROGRAMADA", f"Programada – {m.group(1).strip(' -')}"
    return None, None


def _sugerencia(unidad: str, unidades: Sequence[Unidad]) -> str:
    claves = {_clave(u.nombre): u.nombre for u in unidades}
    if _clave(unidad) in claves:
        return f" ¿Quisiste decir «{claves[_clave(unidad)]}»?"
    parecidas = difflib.get_close_matches(_clave(unidad), list(claves), n=1, cutoff=0.75)
    return f" ¿Quisiste decir «{claves[parecidas[0]]}»?" if parecidas else ""


def resolver_unidad(valor: str, unidades: Sequence[Unidad]) -> Optional[Unidad]:
    """Por nombre normalizado (prioridad) o por código de la ubicación, como la base."""
    clave = normalizar_unidad(valor)
    for u in unidades:
        if normalizar_unidad(u.nombre) == clave:
            return u
    for u in unidades:
        if u.codigo.upper() == valor.strip().upper():
            return u
    return None


def validar_filas(texto: str, separador: str, unidades: Sequence[Unidad]) -> List[FilaTareaCsv]:
    """Valida TODAS las filas. Levanta CsvInvalido con cada error (fila = línea del archivo)."""
    errores: List[tuple] = []
    invalidas: List[str] = []
    filas: List[FilaTareaCsv] = []
    vistos: Dict[str, int] = {}
    lector = csv.reader(io.StringIO(texto, newline=""), delimiter=separador)
    next(lector, None)   # encabezado (ya validado)
    linea_siguiente = lector.line_num + 1
    for celdas in lector:
        numero, linea_siguiente = linea_siguiente, lector.line_num + 1
        celdas = [_texto(c) for c in celdas]
        if not any(celdas) or celdas[0].startswith("#"):
            continue
        if len(celdas) != len(COLUMNAS):
            if len(celdas) > len(COLUMNAS) and not any(celdas[len(COLUMNAS):]):
                celdas = celdas[:len(COLUMNAS)]
            else:
                errores.append((numero, f"tiene {len(celdas)} columnas y se esperan {len(COLUMNAS)} "
                                        "(¿un texto con el separador sin comillas?)"))
                continue
        (codigo, unidad_txt, frec_txt, plazo_txt, prio_txt, amarillo_txt, bloque, ubicacion, titulo, descripcion,
         tiempo_txt, vence_txt) = celdas
        propios: List[str] = []

        codigo = codigo.upper()
        if not codigo:
            propios.append("falta el ID")
        elif not RE_ID.fullmatch(codigo):
            propios.append(f"ID inválido ({codigo}): letras, números, guiones, puntos o guiones bajos (máx. 40)")
        elif codigo in vistos:
            propios.append(f"el ID {codigo} está repetido (ya aparece en la fila {vistos[codigo]})")
        else:
            vistos[codigo] = numero

        unidad = None
        if not unidad_txt:
            propios.append("falta la Unidad")
        else:
            unidad = resolver_unidad(unidad_txt, unidades)
            if unidad is None:
                propios.append(f"la unidad «{unidad_txt}» no existe o no está vigente."
                               + _sugerencia(unidad_txt, unidades))
                invalidas.append(unidad_txt)

        frecuencia, etiqueta = frecuencia_desde_csv(frec_txt)
        if frecuencia is None:
            propios.append(f"Frecuencia inválida ({frec_txt or 'vacía'}). Valores: {EJEMPLOS_FRECUENCIA}")
        elif len(etiqueta) > LARGO_FRECUENCIA:
            propios.append(f"la Frecuencia supera {LARGO_FRECUENCIA} caracteres")

        plazo, error = _entero(plazo_txt, "Plazo (días)", 1)
        if error:
            propios.append(error)
        amarillo, error = _entero(amarillo_txt, "Amarillo (días antes)", 0)
        if error:
            propios.append(error)
        if plazo is not None and amarillo is not None and amarillo >= plazo:
            propios.append(f"Amarillo (días antes) ({amarillo}) tiene que ser menor que el Plazo ({plazo})")

        prioridad = PRIORIDADES.get(_clave(prio_txt))
        if prioridad is None:
            propios.append(f"Prioridad inválida ({prio_txt or 'vacía'}): Crítica, Alta o Media")

        if not titulo:
            propios.append("falta la Tarea")
        elif len(titulo) > LARGO_TITULO:
            propios.append(f"la Tarea supera {LARGO_TITULO} caracteres ({len(titulo)})")
        if len(bloque) > LARGO_BLOQUE:
            propios.append(f"el Bloque supera {LARGO_BLOQUE} caracteres")
        if len(ubicacion) > LARGO_UBICACION:
            propios.append(f"la Ubicación supera {LARGO_UBICACION} caracteres")

        tiempo, error = _entero(tiempo_txt, "Tiempo est. (min)", 0, opcional=True)
        if error:
            propios.append(error)

        vence = VENCE_DESDE.get(_clave(vence_txt))
        if vence is None:
            propios.append(f"Vence desde inválido ({vence_txt or 'vacío'}): "
                           "Última realización o Fecha de certificado/sello")

        if propios:
            errores.extend((numero, e) for e in propios)
            continue
        filas.append(FilaTareaCsv(
            fila=numero, codigo=codigo, unidad=unidad.nombre, ubicacion_id=unidad.id, frecuencia=frecuencia,
            frecuencia_etiqueta=etiqueta, plazo_dias=plazo, prioridad=prioridad, amarillo_dias=amarillo,
            bloque=bloque, ubicacion_detalle=ubicacion, titulo=titulo, descripcion=descripcion,
            tiempo_estimado_min=tiempo, vence_desde=vence))
        if len(filas) > MAX_FILAS:
            errores.append((0, f"El archivo supera las {MAX_FILAS} tareas."))
            break

    if not errores and not filas:
        errores.append((0, "El archivo no tiene tareas (solo encabezado, filas vacías o comentarios «#»)."))
    if errores:
        raise CsvInvalido(errores, [u.nombre for u in unidades], invalidas)
    return filas


def leer_contenido(contenido: bytes, archivo: str, unidades: Sequence[Unidad]) -> PlanCsv:
    texto = decodificar(contenido)
    separador = detectar_separador(texto)
    return PlanCsv(archivo=archivo, huella=huella_bytes(contenido), separador=separador,
                   filas=validar_filas(texto, separador, unidades))


def leer_csv(ruta: Path | str, unidades: Sequence[Unidad]) -> PlanCsv:
    ruta = Path(ruta)
    return leer_contenido(ruta.read_bytes(), ruta.name, unidades)


# =============================================================================
# Plantilla / exportación
# =============================================================================

def fila_desde_tarea(t: Mapping[str, Any], unidades_por_id: Mapping[str, str]) -> Optional[List[str]]:
    """Una tarea o preventivo con ID (codigo_externo) de una unidad vigente -> fila del CSV."""
    if not t.get("codigo_externo") or not t.get("ubicacion_id") or t["ubicacion_id"] not in unidades_por_id:
        return None
    if t.get("intervalo_dias") is not None and t.get("frecuencia") is None:     # preventivo (programada)
        frecuencia = t.get("frecuencia_etiqueta") or "Programada"
        plazo, amarillo = t.get("intervalo_dias"), t.get("aviso_dias") or 0
    else:
        frecuencia = t.get("frecuencia_etiqueta") or FRECUENCIAS_CSV.get(t.get("frecuencia") or "", "")
        plazo, amarillo = t.get("plazo_dias"), t.get("amarillo_dias")
    prioridad = t.get("prioridad") or ("CRITICA" if t.get("critica") else "MEDIA")
    tiempo = t.get("tiempo_estimado_min")
    return [t["codigo_externo"], unidades_por_id[t["ubicacion_id"]], frecuencia,
            "" if plazo is None else str(plazo), PRIORIDADES_CSV.get(prioridad, prioridad),
            "" if amarillo is None else str(amarillo), t.get("bloque") or "", t.get("ubicacion_detalle") or "",
            t.get("titulo") or "", t.get("descripcion") or "", "" if tiempo is None else str(tiempo),
            VENCE_DESDE_CSV.get(t.get("vence_desde") or "ULTIMA_REALIZACION", "Última realización")]


def _ejemplos(unidad: str) -> List[List[str]]:
    return [
        ["#EJ-S-01", unidad, "Semanal", "7", "Crítica", "2", "1. Vehículo", "Cabina", "Nivel de combustible",
         "Tablero en 3/4 o más. Si está por debajo, cargar antes de cerrar la tarea.", "2", "Última realización"],
        ["#EJ-M-01", unidad, "Mensual", "30", "Alta", "5", "1. Vehículo", "Motor", "Baterías del vehículo",
         "Bornes limpios y ajustados. Tensión en reposo 12,6 V o más por batería.", "10", "Última realización"],
        ["#EJ-A-01", unidad, "Programada – Anual", "365", "Crítica", "45", "1. Vehículo", "Documentación",
         "VTV / RTO", "Vencimiento según oblea/certificado. Sacar turno con anticipación.", "",
         "Fecha de certificado/sello"],
    ]


def _comentario(texto: str, unidad: str = "") -> List[str]:
    return ["#", unidad, texto] + [""] * (len(COLUMNAS) - 3)


def generar_plantilla(unidades: Sequence[Unidad], tareas: Iterable[Mapping[str, Any]] = (),
                      separador: str = SEPARADOR_PLANTILLA) -> bytes:
    """CSV en UTF-8 con BOM: encabezados exactos, las tareas actuales con ID (para editar y
    reimportar) o, si no hay, filas de ejemplo comentadas; y las unidades vigentes y los valores
    admitidos como comentarios («#»: el importador los ignora)."""
    unidades_por_id = {u.id: u.nombre for u in unidades}
    filas_tareas = [f for f in (fila_desde_tarea(t, unidades_por_id) for t in tareas) if f]
    filas_tareas.sort(key=lambda f: f[0])

    salida = io.StringIO(newline="")
    w = csv.writer(salida, delimiter=separador, lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
    w.writerow(COLUMNAS)
    w.writerows(filas_tareas)
    if not filas_tareas:
        w.writerow(_comentario("Filas de ejemplo: quitá el «#» del ID (y poné un ID propio) para importarlas."))
        w.writerows(_ejemplos(unidades[0].nombre if unidades else "MAN TGM-250"))
    w.writerow(_comentario("Las filas cuyo ID empieza con «#» no se importan. Unidades vigentes "
                           "(columna Unidad, escribilas tal cual):"))
    for u in unidades:
        w.writerow(_comentario(f"UNIDAD VIGENTE (código {u.codigo})", u.nombre))
    if not unidades:
        w.writerow(_comentario("(No hay unidades vigentes: cargá primero el inventario.)"))
    w.writerow(_comentario(f"Frecuencia: {EJEMPLOS_FRECUENCIA}. Prioridad: Crítica, Alta o Media. "
                           "Vence desde: Última realización o Fecha de certificado/sello. "
                           "Amarillo (días antes) < Plazo (días). Tiempo est. (min) puede ir vacío."))
    return salida.getvalue().encode("utf-8-sig")

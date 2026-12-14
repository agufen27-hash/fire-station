"""
Importación masiva del inventario desde Excel (SOLO ADMIN, todo o nada).

Planilla (modelo: Inventario_General_FireStation.xlsx), hoja «inventario»,
encabezados en la fila 1, columnas A a F (de la G en adelante se ignora:
ahí van las instrucciones):

  ubicacion_principal  obligatoria   "MAN TGM-250", "Cuartel Central - Depósito"
  sub_ubicacion        obligatoria   "Cabina delantera", "Cajón N° 5"
  codigo_correlativo   opcional      "DAF-C1.1"; vacío = próximo correlativo de la ubicación
  descripcion_item     obligatoria   "Handy Yaesu FT-270 (x2)": el "(xN)" final es la cantidad
  numero_serie         opcional
  categoria_activo     obligatoria   Equipamiento | Medicina | Herramienta | EPP | Comunicaciones

Flujo:
  1. `leer_planilla` valida TODAS las filas en la PC y junta los errores con su
     número de fila (`PlanillaInvalida`): si hay alguno no se manda nada.
  2. `InventarioCliente.importar` manda el plan a `rpc_inventario_importar`,
     que vuelve a validar y escribe todo en UNA transacción (si una fila falla
     no queda nada a medias) y deja la carga en la auditoría con el operador.

Plantilla vacía para completar: `generar_plantilla` (plantilla_inventario_fire_station.xlsx,
SOLO ADMIN como la importación): hoja «inventario» con los encabezados y las
instrucciones (columna H), hoja «ejemplos» con filas de referencia y hoja
«ubicaciones» con las ubicaciones vigentes. Solo se importa la hoja «inventario».

Las ubicaciones que no existen se crean con un código corto (el prefijo que ya
usan sus códigos en la planilla, ej. "M250", o las iniciales del nombre) y
tipo MOVIL, salvo que el nombre indique un depósito / cuartel.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

HOJA = "inventario"
COLUMNAS_OBLIGATORIAS = ("ubicacion_principal", "sub_ubicacion", "descripcion_item", "categoria_activo")
COLUMNAS_OPCIONALES = ("codigo_correlativo", "numero_serie")
ULTIMA_COLUMNA = 6  # F: de la G en adelante son instrucciones

# categoria_activo de la planilla -> categoría del inventario
CATEGORIAS_PLANILLA = {
    "equipamiento": "EQUIPAMIENTO",
    "medicina": "MEDICO",
    "herramienta": "HERRAMIENTA",
    "epp": "EPP",
    "comunicaciones": "COMUNICACIONES",
}
NOMBRES_CATEGORIAS = "Equipamiento, Medicina, Herramienta, EPP o Comunicaciones"

RE_CODIGO = re.compile(r"[A-Z0-9][A-Z0-9.-]{1,39}")
RE_CODIGO_UBICACION = re.compile(r"[A-Z][A-Z0-9]{1,5}")
_RE_CANTIDAD = re.compile(r"\s*\(\s*x\s*(\d{1,6})\s*\)\s*$", re.IGNORECASE)
_RE_DEPOSITO = re.compile(r"dep[oó]sito|cuartel|pa[ñn]ol|almac[eé]n", re.IGNORECASE)
MAX_ERRORES_MOSTRADOS = 15
MAX_FILAS = 5000
NOMBRE_PLANTILLA = "plantilla_inventario_fire_station.xlsx"
ENCABEZADOS_PLANTILLA = ("ubicacion_principal", "sub_ubicacion", "codigo_correlativo", "descripcion_item",
                         "numero_serie", "categoria_activo")
EJEMPLOS_PLANTILLA = (
    ("MAN TGM-250", "Cabina delantera", "", "Handy Yaesu FT-270 (x2)", "", "Comunicaciones"),
    ("MAN TGM-250", "Cajón N° 5", "", "Hacha de bombero", "", "Herramienta"),
    ("Autobomba 1", "Bolso de Trauma", "A1-12", "Collar cervical adulto (x3)", "", "Medicina"),
    ("Cuartel Central - Depósito", "Estantería ERA", "", "Equipo autónomo MSA G1", "MSA-123456", "EPP"),
    ("Cuartel Central - Depósito", "Pañol", "DAF-C1.1", "Motosierra Stihl MS 382", "1234567", "Equipamiento"),
)
INSTRUCCIONES_PLANTILLA = (
    "INSTRUCCIONES — no escribir de la G en adelante (no se importa)",
    "1 fila por ítem, desde la fila 2. No modificar la fila 1.",
    "ubicacion_principal (obligatoria): móvil o depósito, ej. «MAN TGM-250». Ver hoja «ubicaciones».",
    "sub_ubicacion (obligatoria): cajón, bolso o estante, ej. «Cajón N° 5».",
    "codigo_correlativo (opcional): vacío = próximo número de la ubicación (A1-01, A1-02…).",
    "descripcion_item (obligatoria): «(xN)» al final = cantidad, ej. «Handy (x2)».",
    "numero_serie (opcional).",
    f"categoria_activo (obligatoria): {NOMBRES_CATEGORIAS}.",
    "Todo o nada: si una fila tiene un error no se importa ninguna. Ejemplos en la hoja «ejemplos».",
)


class PlanillaInvalida(ValueError):
    """La planilla no se puede importar. `errores`: [(fila, mensaje)]; fila 0 = la planilla entera."""

    def __init__(self, errores: Sequence[tuple]) -> None:
        self.errores = list(errores)
        lineas = [(f"Fila {f}: {m}" if f else m) for f, m in self.errores[:MAX_ERRORES_MOSTRADOS]]
        if len(self.errores) > MAX_ERRORES_MOSTRADOS:
            lineas.append(f"… y {len(self.errores) - MAX_ERRORES_MOSTRADOS} error(es) más.")
        super().__init__("\n".join(lineas))


@dataclass(frozen=True)
class FilaImportacion:
    fila: int
    ubicacion: str
    sububicacion: str
    codigo: Optional[str]
    nombre: str
    categoria: str
    numero_serie: Optional[str]
    cantidad: int = 1

    def datos(self) -> Dict[str, Any]:
        return {"fila": self.fila, "ubicacion": self.ubicacion, "sububicacion": self.sububicacion,
                "codigo": self.codigo, "nombre": self.nombre, "categoria": self.categoria,
                "numero_serie": self.numero_serie, "cantidad": self.cantidad}


@dataclass(frozen=True)
class UbicacionPropuesta:
    nombre: str
    codigo: str
    tipo: str

    def datos(self) -> Dict[str, str]:
        return {"nombre": self.nombre, "codigo": self.codigo, "tipo": self.tipo}


@dataclass
class PlanImportacion:
    archivo: str
    huella: str
    filas: List[FilaImportacion]
    ubicaciones: List[UbicacionPropuesta] = field(default_factory=list)

    @property
    def nombres_ubicaciones(self) -> List[str]:
        vistos: Dict[str, str] = {}
        for f in self.filas:
            vistos.setdefault(_clave(f.ubicacion), f.ubicacion)
        return list(vistos.values())

    def ubicaciones_nuevas(self, existentes: Iterable[str]) -> List[str]:
        """Nombres de la planilla que no coinciden con ninguna ubicación activa."""
        ya = {_clave(n) for n in existentes}
        return [n for n in self.nombres_ubicaciones if _clave(n) not in ya]


@dataclass(frozen=True)
class ResultadoImportacion:
    importacion_id: Optional[str]
    ubicaciones_creadas: int
    sububicaciones_creadas: int
    items_creados: int


# -----------------------------------------------------------------------------
# Utilidades
# -----------------------------------------------------------------------------

def _sin_tildes(texto: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", texto) if unicodedata.category(c) != "Mn")


def _clave(texto: str) -> str:
    """Comparación de nombres como la base: sin mayúsculas ni espacios de más."""
    return " ".join(texto.split()).lower()


def _texto(valor: Any) -> str:
    if valor is None:
        return ""
    if isinstance(valor, float) and valor.is_integer():
        valor = int(valor)  # 12345.0 de una celda numérica -> "12345"
    return " ".join(str(valor).split())


def separar_cantidad(descripcion: str) -> tuple:
    """'Handy Yaesu FT-270 (x2)' -> ('Handy Yaesu FT-270', 2). '(varios)' queda en el nombre."""
    m = _RE_CANTIDAD.search(descripcion)
    if not m or int(m.group(1)) < 1:
        return descripcion, 1
    return descripcion[:m.start()].strip() or descripcion, int(m.group(1))


def categoria_desde_planilla(valor: str) -> Optional[str]:
    return CATEGORIAS_PLANILLA.get(_sin_tildes(valor).strip().lower())


def tipo_ubicacion(nombre: str) -> str:
    return "DEPOSITO" if _RE_DEPOSITO.search(nombre) else "MOVIL"


def codigo_ubicacion(nombre: str, codigos_items: Iterable[str] = ()) -> str:
    """Código corto (A-Z + hasta 5 alfanuméricos) para una ubicación nueva: el
    prefijo más usado en los códigos de sus ítems ('M250-P3.1' -> 'M250') o,
    si no hay, las iniciales del nombre ('Cuartel Central - Depósito' -> 'CCD').
    La base garantiza que sea único (si está tomado usa una variante)."""
    prefijos = Counter(c.split("-", 1)[0] for c in codigos_items if "-" in c)
    for prefijo, _ in prefijos.most_common():
        if RE_CODIGO_UBICACION.fullmatch(prefijo):
            return prefijo
    palabras = re.findall(r"[A-Z0-9]+", _sin_tildes(nombre).upper())
    iniciales = "".join(p if p.isdigit() else p[0] for p in palabras)
    if not iniciales or not iniciales[0].isalpha():
        iniciales = "U" + iniciales
    if len(iniciales) < 2:
        iniciales = (palabras[0] if palabras else "UB")[:3]
    return iniciales[:6] if len(iniciales) >= 2 else "UB"


def huella_archivo(ruta: Path) -> str:
    h = hashlib.sha256()
    with open(ruta, "rb") as f:
        for bloque in iter(lambda: f.read(1 << 16), b""):
            h.update(bloque)
    return h.hexdigest()


# -----------------------------------------------------------------------------
# Lectura y validación
# -----------------------------------------------------------------------------

def validar_filas(filas_crudas: Iterable[tuple]) -> List[FilaImportacion]:
    """filas_crudas: (n° de fila, {columna: valor}). Devuelve las filas listas o
    levanta PlanillaInvalida con TODOS los errores (fila exacta de cada uno)."""
    errores: List[tuple] = []
    filas: List[FilaImportacion] = []
    for numero, celdas in filas_crudas:
        valores = {k: _texto(v) for k, v in celdas.items()}
        if not any(valores.values()):
            continue  # fila vacía
        faltan = [c for c in COLUMNAS_OBLIGATORIAS if not valores.get(c)]
        if faltan:
            errores.append((numero, "falta " + ", ".join(faltan)))
            continue
        categoria = categoria_desde_planilla(valores["categoria_activo"])
        if categoria is None:
            errores.append((numero, f"categoria_activo «{valores['categoria_activo']}» inválida "
                                    f"(usar {NOMBRES_CATEGORIAS})"))
            continue
        codigo = valores.get("codigo_correlativo", "").upper() or None
        if codigo is not None and not RE_CODIGO.fullmatch(codigo):
            errores.append((numero, f"codigo_correlativo «{codigo}» inválido (letras, números, guiones y puntos; "
                                    "máx. 40)"))
            continue
        nombre, cantidad = separar_cantidad(valores["descripcion_item"])
        largos = (("ubicacion_principal", 80), ("sub_ubicacion", 80), ("numero_serie", 100))
        largo_mal = [c for c, maximo in largos if len(valores.get(c, "")) > maximo]
        if len(nombre) > 120:
            largo_mal.append("descripcion_item")
        if largo_mal:
            errores.append((numero, "texto demasiado largo en " + ", ".join(largo_mal)))
            continue
        filas.append(FilaImportacion(
            fila=numero, ubicacion=valores["ubicacion_principal"], sububicacion=valores["sub_ubicacion"],
            codigo=codigo, nombre=nombre, categoria=categoria,
            numero_serie=valores.get("numero_serie") or None, cantidad=cantidad))

    primera_fila: Dict[str, int] = {}
    for f in filas:
        if f.codigo is None:
            continue
        if f.codigo in primera_fila:
            errores.append((f.fila, f"el código {f.codigo} ya está en la fila {primera_fila[f.codigo]}"))
        else:
            primera_fila[f.codigo] = f.fila
    if not filas and not errores:
        errores.append((0, "La planilla no tiene filas con datos."))
    if len(filas) > MAX_FILAS:
        errores.append((0, f"La planilla tiene {len(filas)} filas: el máximo por importación es {MAX_FILAS}."))
    if errores:
        raise PlanillaInvalida(sorted(errores, key=lambda e: e[0]))
    return filas


def leer_planilla(ruta: Path | str) -> PlanImportacion:
    """Lee la hoja «inventario» (columnas A-F) y devuelve el plan validado."""
    from openpyxl import load_workbook

    ruta = Path(ruta)
    try:
        libro = load_workbook(ruta, read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 - archivo dañado, abierto o no es .xlsx
        raise PlanillaInvalida([(0, f"No se pudo abrir el Excel: {exc}")]) from exc
    try:
        hoja = next((h for h in libro.worksheets if h.title.strip().lower() == HOJA), None)
        if hoja is None:
            raise PlanillaInvalida([(0, f"El Excel no tiene la hoja «{HOJA}».")])
        filas = hoja.iter_rows(min_row=1, max_col=ULTIMA_COLUMNA, values_only=True)
        encabezado = [_texto(v).lower() for v in next(filas, ())]
        indices = {nombre: i for i, nombre in enumerate(encabezado) if nombre}
        faltan = [c for c in COLUMNAS_OBLIGATORIAS if c not in indices]
        if faltan:
            raise PlanillaInvalida([(1, "faltan los encabezados " + ", ".join(faltan) +
                                     " (no modificar la fila 1, columnas A a F)")])
        columnas = [c for c in COLUMNAS_OBLIGATORIAS + COLUMNAS_OPCIONALES if c in indices]
        crudas = ((n, {c: (fila[indices[c]] if indices[c] < len(fila) else None) for c in columnas})
                  for n, fila in enumerate(filas, start=2))
        validas = validar_filas(crudas)
    finally:
        libro.close()
    plan = PlanImportacion(archivo=ruta.name, huella=huella_archivo(ruta), filas=validas)
    plan.ubicaciones = proponer_ubicaciones(plan.filas)
    return plan


def generar_plantilla(ruta: Path | str, ubicaciones: Iterable[tuple] = ()) -> Path:
    """Escribe la plantilla vacía del importador. `ubicaciones`: (código, nombre, tipo)
    vigentes, para la hoja de referencia. La guarda de rol la hace quien la llama
    (InventarioCliente.exigir_admin / la página de Inventario)."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    negrita = Font(bold=True)
    relleno = PatternFill("solid", fgColor="FFE5E5")
    libro = Workbook()
    hoja = libro.active
    hoja.title = HOJA
    hoja.append(list(ENCABEZADOS_PLANTILLA))
    for celda in hoja[1]:
        celda.font, celda.fill = negrita, relleno
    for fila, texto in enumerate(INSTRUCCIONES_PLANTILLA, start=1):
        hoja.cell(row=fila, column=ULTIMA_COLUMNA + 2, value=texto).font = negrita if fila == 1 else Font(italic=True)
    for letra, ancho in zip("ABCDEFGH", (30, 24, 20, 44, 18, 20, 3, 90)):
        hoja.column_dimensions[letra].width = ancho
    hoja.freeze_panes = "A2"

    ejemplos = libro.create_sheet("ejemplos")
    ejemplos.append(list(ENCABEZADOS_PLANTILLA))
    for celda in ejemplos[1]:
        celda.font = negrita
    for fila in EJEMPLOS_PLANTILLA:
        ejemplos.append(list(fila))
    for letra, ancho in zip("ABCDEF", (30, 24, 20, 44, 18, 20)):
        ejemplos.column_dimensions[letra].width = ancho

    referencia = libro.create_sheet("ubicaciones")
    referencia.append(["codigo", "ubicacion_principal (copiar tal cual)", "tipo"])
    for celda in referencia[1]:
        celda.font = negrita
    for codigo, nombre, tipo in ubicaciones:
        referencia.append([codigo, nombre, tipo])
    for letra, ancho in zip("ABC", (12, 40, 16)):
        referencia.column_dimensions[letra].width = ancho

    ruta = Path(ruta)
    libro.save(ruta)
    return ruta


def proponer_ubicaciones(filas: Sequence[FilaImportacion]) -> List[UbicacionPropuesta]:
    """Código y tipo sugeridos para cada ubicación de la planilla (la base solo
    los usa para las que no existan todavía)."""
    codigos: Dict[str, List[str]] = {}
    nombres: Dict[str, str] = {}
    for f in filas:
        clave = _clave(f.ubicacion)
        nombres.setdefault(clave, f.ubicacion)
        if f.codigo:
            codigos.setdefault(clave, []).append(f.codigo)
    propuestas, usados = [], set()
    for clave, nombre in nombres.items():
        codigo = base = codigo_ubicacion(nombre, codigos.get(clave, ()))
        n = 1
        while codigo in usados:  # dos ubicaciones nuevas con las mismas iniciales
            n += 1
            codigo = base[:6 - len(str(n))] + str(n)
        usados.add(codigo)
        propuestas.append(UbicacionPropuesta(nombre=nombre, codigo=codigo, tipo=tipo_ubicacion(nombre)))
    return propuestas

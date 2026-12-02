"""
Ficha del móvil con su Bitácora de Mantenimiento y Reparaciones.

Se abre desde Personal y Unidades → botón "🔧 Bitácora" de cada unidad.
Arriba, los datos de la unidad y un resumen (intervenciones, último km /
horas, costo acumulado); abajo, la tabla cronológica (la más reciente
primero) con "➕ Registrar intervención", "Editar" y "Eliminar".

Permisos (los decide MainWindow): ver, cualquiera; registrar, un operador
identificado o un Administrador; editar / eliminar, solo Administrador.
La lógica y validación están en app/services/bitacora_movil.py.
"""

from __future__ import annotations

from typing import List, Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app.db import get_session
from app.models import TIPOS_MANTENIMIENTO, Movil
from app.services import bitacora_movil
from app.services.bitacora_movil import Intervencion
from app.ui import theme
from app.ui.widgets import DateField

COLUMNAS = ["Fecha", "Tipo", "Km", "Horas", "Trabajos realizados", "Taller / Mecánico", "Costo", "Registró"]
COL_DESCRIPCION, COL_COSTO = 4, 6
TONO_TIPO = {"Preventivo": "verde_texto", "Correctivo": "rojo", "Service oficial": "azul_texto"}


def formato_pesos(valor: Optional[float]) -> str:
    if valor is None:
        return "—"
    entero, decimales = f"{valor:,.2f}".split(".")
    return f"$ {entero.replace(',', '.')},{decimales}"


def formato_km(valor: Optional[int]) -> str:
    return "—" if valor is None else f"{valor:,}".replace(",", ".") + " km"


def formato_horas(valor: Optional[float]) -> str:
    return "—" if valor is None else f"{valor:g} h"


# ---------------------------------------------------------------------------
# Alta / edición de una intervención
# ---------------------------------------------------------------------------

class DialogoIntervencion(QDialog):
    """Formulario de una intervención. Los campos numéricos en 0 quedan
    como "sin dato" (muchas unidades llevan solo km, o solo horas)."""

    def __init__(self, nombre_movil: str, intervencion: Optional[Intervencion] = None,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._id = intervencion.id if intervencion else None
        self.setWindowTitle(("Editar" if intervencion else "Registrar") + f" intervención — {nombre_movil}")
        self.setMinimumWidth(520)
        form = QFormLayout(self)

        self.campo_fecha = DateField(self)
        form.addRow(theme.etiqueta_requerida("Fecha"), self.campo_fecha)

        self.combo_tipo = QComboBox(self)
        self.combo_tipo.addItem("— Seleccionar —", None)
        for tipo in TIPOS_MANTENIMIENTO:
            self.combo_tipo.addItem(tipo, tipo)
        form.addRow(theme.etiqueta_requerida("Tipo de mantenimiento"), self.combo_tipo)

        uso = QHBoxLayout()
        self.spin_km = QSpinBox(self)
        self.spin_km.setRange(0, bitacora_movil.KM_MAXIMO)
        self.spin_km.setGroupSeparatorShown(True)
        self.spin_km.setSuffix(" km")
        self.spin_km.setSpecialValueText("Sin dato")
        self.spin_horas = QDoubleSpinBox(self)
        self.spin_horas.setRange(0, bitacora_movil.HORAS_MAXIMO)
        self.spin_horas.setDecimals(1)
        self.spin_horas.setSuffix(" h")
        self.spin_horas.setSpecialValueText("Sin dato")
        uso.addWidget(QLabel("Kilometraje", self))
        uso.addWidget(self.spin_km, 1)
        uso.addWidget(QLabel("Horas de uso", self))
        uso.addWidget(self.spin_horas, 1)
        form.addRow("Uso de la unidad", uso)

        self.texto_descripcion = QPlainTextEdit(self)
        self.texto_descripcion.setPlaceholderText("Ej.: cambio de aceite y filtros, revisión de frenos…")
        self.texto_descripcion.setMinimumHeight(110)
        form.addRow(theme.etiqueta_requerida("Trabajos realizados"), self.texto_descripcion)

        self.entry_taller = QLineEdit(self)
        self.entry_taller.setMaxLength(120)
        self.entry_taller.setPlaceholderText("Taller, concesionario o mecánico")
        form.addRow("Taller / Mecánico", self.entry_taller)

        self.spin_costo = QDoubleSpinBox(self)
        self.spin_costo.setRange(0, bitacora_movil.COSTO_MAXIMO)
        self.spin_costo.setDecimals(2)
        self.spin_costo.setGroupSeparatorShown(True)
        self.spin_costo.setPrefix("$ ")
        self.spin_costo.setSpecialValueText("Sin dato")
        form.addRow("Costo", self.spin_costo)

        self.label_error = QLabel("", self)
        self.label_error.setWordWrap(True)
        theme.set_tono(self.label_error, "error")
        self.label_error.hide()
        form.addRow(self.label_error)

        botones = QHBoxLayout()
        botones.addStretch(1)
        boton_cancelar = QPushButton("Cancelar", self)
        boton_cancelar.clicked.connect(self.reject)
        self.boton_guardar = QPushButton("Guardar", self)
        self.boton_guardar.setObjectName("botonGuardar")
        self.boton_guardar.clicked.connect(self._aceptar)
        botones.addWidget(boton_cancelar)
        botones.addWidget(self.boton_guardar)
        form.addRow(botones)

        if intervencion is not None:
            self._cargar(intervencion)

    def _cargar(self, i: Intervencion) -> None:
        self.campo_fecha.set_value(i.fecha)
        self.combo_tipo.setCurrentIndex(max(self.combo_tipo.findData(i.tipo), 0))
        self.spin_km.setValue(i.kilometraje or 0)
        self.spin_horas.setValue(i.horas_uso or 0.0)
        self.texto_descripcion.setPlainText(i.descripcion)
        self.entry_taller.setText(i.taller or "")
        self.spin_costo.setValue(i.costo or 0.0)

    def datos(self) -> Intervencion:
        return Intervencion(
            id=self._id,
            fecha=self.campo_fecha.value(),
            tipo=self.combo_tipo.currentData() or "",
            descripcion=self.texto_descripcion.toPlainText().strip(),
            kilometraje=self.spin_km.value() or None,
            horas_uso=self.spin_horas.value() or None,
            taller=self.entry_taller.text().strip() or None,
            costo=self.spin_costo.value() or None,
        )

    def _aceptar(self) -> None:
        errores = bitacora_movil.validar(self.datos())
        if errores:
            self.label_error.setText("\n".join(f"⚠ {e}" for e in errores))
            self.label_error.show()
            return
        self.accept()


# ---------------------------------------------------------------------------
# Ficha del móvil + bitácora
# ---------------------------------------------------------------------------

class DialogoBitacoraMovil(QDialog):
    def __init__(self, movil_id: int, puede_registrar: bool, puede_editar: bool,
                 operador_id: Optional[int] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._movil_id = movil_id
        self._operador_id = operador_id
        self._puede_registrar = puede_registrar
        self._puede_editar = puede_editar
        self._intervenciones: List[Intervencion] = []

        with get_session() as session:
            movil = session.get(Movil, movil_id)
            if movil is None:
                raise ValueError("La unidad ya no existe.")
            self.nombre_movil = movil.nombre_identificador
            datos = [
                ("Unidad", movil.nombre_identificador),
                ("Nº Móvil", movil.numero_movil or "—"),
                ("Tipo", movil.tipo or "—"),
                ("Marca / Modelo", " ".join(x for x in (movil.marca, movil.modelo) if x) or "—"),
                ("Año", str(movil.anio) if movil.anio else "—"),
                ("Dominio", movil.dominio or "—"),
                ("Estado", movil.estado or ("Operativo" if movil.activo else "Fuera de servicio")),
            ]

        self.setWindowTitle(f"Ficha y bitácora de mantenimiento — {self.nombre_movil}")
        self.resize(1100, 640)
        layout = QVBoxLayout(self)

        # -- Ficha de la unidad
        ficha = QFrame(self)
        ficha.setObjectName("seccionFormulario")
        grid = QGridLayout(ficha)
        for i, (rotulo, valor) in enumerate(datos):
            etiqueta = QLabel(rotulo, ficha)
            etiqueta.setProperty("muted", True)
            texto = QLabel(f"<b>{valor}</b>", ficha)
            texto.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            grid.addWidget(etiqueta, 0, i)
            grid.addWidget(texto, 1, i)
        layout.addWidget(ficha)

        # -- Resumen
        self.label_resumen = QLabel("", self)
        self.label_resumen.setWordWrap(True)
        theme.set_tono(self.label_resumen, "info")
        layout.addWidget(self.label_resumen)

        # -- Barra de acciones
        barra = QHBoxLayout()
        titulo = QLabel("<b>🔧 Bitácora de mantenimiento y reparaciones</b>", self)
        barra.addWidget(titulo)
        barra.addStretch(1)
        self.boton_registrar = QPushButton("➕ Registrar intervención", self)
        self.boton_registrar.setObjectName("botonGuardar")
        self.boton_registrar.clicked.connect(self.registrar)
        self.boton_registrar.setEnabled(puede_registrar)
        if not puede_registrar:
            self.boton_registrar.setToolTip("Identificate como operador (chip 👤 de la barra superior) para registrar.")
        self.boton_editar = QPushButton("Editar", self)
        self.boton_editar.clicked.connect(self.editar_seleccionada)
        self.boton_eliminar = QPushButton("Eliminar", self)
        self.boton_eliminar.setObjectName("botonQuitarFila")
        self.boton_eliminar.clicked.connect(self.eliminar_seleccionada)
        for boton in (self.boton_editar, self.boton_eliminar):
            if not puede_editar:
                boton.setToolTip("Solo Administrador")
        barra.addWidget(self.boton_registrar)
        barra.addWidget(self.boton_editar)
        barra.addWidget(self.boton_eliminar)
        layout.addLayout(barra)

        # -- Tabla cronológica
        self.tabla = QTableWidget(self)
        self.tabla.setColumnCount(len(COLUMNAS))
        self.tabla.setHorizontalHeaderLabels(COLUMNAS)
        self.tabla.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tabla.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tabla.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tabla.setWordWrap(True)
        self.tabla.verticalHeader().setVisible(False)
        cabecera = self.tabla.horizontalHeader()
        cabecera.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        cabecera.setSectionResizeMode(COL_DESCRIPCION, QHeaderView.ResizeMode.Stretch)
        theme.estilizar_tabla(self.tabla)
        self.tabla.itemSelectionChanged.connect(self._actualizar_botones)
        self.tabla.cellDoubleClicked.connect(lambda _f, _c: self.editar_seleccionada())
        layout.addWidget(self.tabla, 1)

        self.label_vacia = QLabel("Todavía no hay intervenciones registradas para esta unidad.", self)
        self.label_vacia.setProperty("muted", True)
        self.label_vacia.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.label_vacia)

        cierre = QHBoxLayout()
        cierre.addStretch(1)
        boton_cerrar = QPushButton("Cerrar", self)
        boton_cerrar.clicked.connect(self.accept)
        cierre.addWidget(boton_cerrar)
        layout.addLayout(cierre)

        self.recargar()

    # -- Datos ---------------------------------------------------------------------

    def recargar(self) -> None:
        self._intervenciones = bitacora_movil.listar(self._movil_id)
        self.tabla.setRowCount(len(self._intervenciones))
        for fila, i in enumerate(self._intervenciones):
            valores = [
                i.fecha.strftime("%d/%m/%Y"), i.tipo, formato_km(i.kilometraje), formato_horas(i.horas_uso),
                i.descripcion, i.taller or "—", formato_pesos(i.costo), i.registrado_por or "—",
            ]
            for columna, valor in enumerate(valores):
                item = QTableWidgetItem(valor)
                if columna == COL_DESCRIPCION:
                    item.setToolTip(i.descripcion)
                elif columna in (0, 2, 3, COL_COSTO):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter if columna == 0
                                          else Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                if columna == 1 and i.tipo in TONO_TIPO:
                    item.setForeground(QColor(theme.color(TONO_TIPO[i.tipo])))
                self.tabla.setItem(fila, columna, item)
        self.tabla.resizeRowsToContents()
        self.tabla.setVisible(bool(self._intervenciones))
        self.label_vacia.setVisible(not self._intervenciones)

        r = bitacora_movil.resumen(self._intervenciones)
        partes = [f"{r.intervenciones} intervención(es)"]
        if r.ultima_fecha:
            partes.append(f"última: {r.ultima_fecha:%d/%m/%Y}")
        if r.ultimo_km is not None:
            partes.append(f"último km registrado: {formato_km(r.ultimo_km)}")
        if r.ultimas_horas is not None:
            partes.append(f"horas: {formato_horas(r.ultimas_horas)}")
        partes.append(f"costo acumulado: {formato_pesos(r.costo_total)}")
        self.label_resumen.setText(" · ".join(partes))
        self._actualizar_botones()

    def _seleccionada(self) -> Optional[Intervencion]:
        filas = self.tabla.selectionModel().selectedRows()
        if not filas:
            return None
        fila = filas[0].row()
        return self._intervenciones[fila] if 0 <= fila < len(self._intervenciones) else None

    def _actualizar_botones(self) -> None:
        hay = self._seleccionada() is not None
        self.boton_editar.setEnabled(self._puede_editar and hay)
        self.boton_eliminar.setEnabled(self._puede_editar and hay)

    # -- Acciones ------------------------------------------------------------------

    def _abrir_formulario(self, intervencion: Optional[Intervencion]) -> None:
        dialogo = DialogoIntervencion(self.nombre_movil, intervencion, self)
        if dialogo.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            bitacora_movil.guardar(self._movil_id, dialogo.datos(), registrado_por_id=self._operador_id)
        except ValueError as e:
            QMessageBox.warning(self, "No se pudo guardar la intervención", str(e))
            return
        self.recargar()

    def registrar(self) -> None:
        if self._puede_registrar:
            self._abrir_formulario(None)

    def editar_seleccionada(self) -> None:
        intervencion = self._seleccionada()
        if intervencion is not None and self._puede_editar:
            self._abrir_formulario(intervencion)

    def eliminar_seleccionada(self) -> None:
        intervencion = self._seleccionada()
        if intervencion is None or not self._puede_editar:
            return
        respuesta = QMessageBox.question(
            self, "Eliminar intervención",
            f"¿Eliminar la intervención del {intervencion.fecha:%d/%m/%Y} ({intervencion.tipo})?\n\n"
            "No se puede deshacer.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        )
        if respuesta == QMessageBox.StandardButton.Yes:
            bitacora_movil.eliminar(intervencion.id)
            self.recargar()

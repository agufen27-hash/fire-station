"""
Diálogos de administración de la jerarquía del inventario y de su trazabilidad
(los abre app/ui/inventario_view.py):

  * DialogoUbicaciones   árbol Ubicación › Sub-ubicación con alta, edición y
                         baja (SOLO ADMIN; el resto lo ve en modo consulta).
                         «📥 Importar Excel»: carga masiva desde la planilla
                         Inventario_General_FireStation.xlsx (todo o nada).
  * DialogoAuditoria     historial inalterable de cambios del inventario
                         (quién, cuándo, antes → después, huella SHA-256).
  * DialogoControles     controles de inventario hechos desde el celular:
                         semáforo por ubicación, novedades (faltantes /
                         dañados) y el historial firmado de cada control.
                         Un control NUNCA modifica el inventario: el ADMIN
                         resuelve cada novedad desde la página (editar o baja).
"""

from __future__ import annotations

from typing import Any, Callable, List, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app.services.inventario_importador import PlanillaInvalida, ResultadoImportacion, leer_planilla
from app.services.inventario_service import (
    ESTADOS_CONTROL_ITEM,
    FRECUENCIAS_CONTROL,
    TIPOS_UBICACION,
    ControlInventario,
    EstadoControl,
    EventoAuditoria,
    InventarioCliente,
    Jerarquia,
    NovedadInventario,
    Sububicacion,
    Ubicacion,
)
from app.ui import theme
from app.ui.libro_guardia_view import formatear_fecha_hora
from app.ui.mantenimiento_view import _ConTareas, _ajustar_columnas_chip, _celda_chip

SEMAFOROS = {"VERDE": "🟢", "AMARILLO": "🟡", "ROJO": "🔴"}
TONO_SEMAFORO = {"VERDE": "ok", "AMARILLO": "alerta", "ROJO": "error"}
ESTADOS_CONTROL = {"AL_DIA": "Al día", "POR_VENCER": "Por vencer", "PENDIENTE": "Nunca controlada",
                   "VENCIDA": "Vencido"}


def _tabla(parent: QWidget, columnas: List[str]) -> QTableWidget:
    tabla = QTableWidget(0, len(columnas), parent)
    tabla.setHorizontalHeaderLabels(columnas)
    tabla.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    tabla.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    tabla.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    tabla.verticalHeader().setVisible(False)
    theme.estilizar_tabla(tabla)
    return tabla


# =============================================================================
# Ubicaciones y sub-ubicaciones
# =============================================================================

class DialogoUbicacion(QDialog):
    def __init__(self, ubicacion: Optional[Ubicacion] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._ubicacion = ubicacion
        self.setWindowTitle(f"Editar ubicación {ubicacion.codigo}" if ubicacion else "Nueva ubicación")
        self.setMinimumWidth(500)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        form.setSpacing(10)
        self.campo_codigo = QLineEdit(self)
        self.campo_codigo.setMaxLength(6)
        self.campo_codigo.setPlaceholderText("Ej. A1 (Autobomba 1), R2, DEP")
        self.campo_nombre = QLineEdit(self)
        self.campo_nombre.setMaxLength(80)
        self.campo_nombre.setPlaceholderText("Ej. Autobomba 1")
        self.combo_tipo = QComboBox(self)
        for codigo, texto in TIPOS_UBICACION.items():
            self.combo_tipo.addItem(texto, codigo)
        self.combo_frecuencia = QComboBox(self)
        for codigo, texto in FRECUENCIAS_CONTROL.items():
            self.combo_frecuencia.addItem(texto, codigo)
        self.campo_orden = QSpinBox(self)
        self.campo_orden.setRange(0, 999)
        self.campo_orden.setValue(100)
        self.campo_observaciones = QPlainTextEdit(self)
        self.campo_observaciones.setFixedHeight(50)
        self.campo_marca = QLineEdit(self)
        self.campo_marca.setPlaceholderText("Marca / modelo del vehículo")
        self.campo_serie = QLineEdit(self)
        self.campo_serie.setPlaceholderText("Dominio / N° de chasis")
        form.addRow(theme.etiqueta_requerida("Código"), self.campo_codigo)
        form.addRow(theme.etiqueta_requerida("Nombre"), self.campo_nombre)
        form.addRow(theme.etiqueta_requerida("Tipo"), self.combo_tipo)
        form.addRow("Control de inventario", self.combo_frecuencia)
        form.addRow("Orden", self.campo_orden)
        form.addRow("Observaciones", self.campo_observaciones)
        form.addRow("Vehículo", self.campo_marca)
        form.addRow("Dominio / chasis", self.campo_serie)
        self._form = form
        layout.addLayout(form)
        self.label_ayuda = QLabel("", self)
        self.label_ayuda.setObjectName("ayudaSeccion")
        self.label_ayuda.setWordWrap(True)
        layout.addWidget(self.label_ayuda)
        self.botones = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
                                        self)
        self.botones.accepted.connect(self.accept)
        self.botones.rejected.connect(self.reject)
        layout.addWidget(self.botones)
        if ubicacion is not None:
            self.campo_codigo.setText(ubicacion.codigo)
            self.campo_nombre.setText(ubicacion.nombre)
            self.combo_tipo.setCurrentIndex(max(0, self.combo_tipo.findData(ubicacion.tipo)))
            self.combo_frecuencia.setCurrentIndex(max(0, self.combo_frecuencia.findData(ubicacion.frecuencia_control)))
            self.campo_orden.setValue(ubicacion.orden)
            self.campo_observaciones.setPlainText(ubicacion.observaciones or "")
            # El código ya numeró ítems (A1-01...): cambiarlo rompería las etiquetas pegadas.
            self.campo_codigo.setEnabled(ubicacion.ultimo_correlativo == 0)
        for senal in (self.campo_codigo.textChanged, self.campo_nombre.textChanged):
            senal.connect(self._actualizar)
        self.combo_tipo.currentIndexChanged.connect(self._actualizar)
        self._actualizar()

    def _actualizar(self) -> None:
        movil = self.combo_tipo.currentData() == "MOVIL"
        nueva = self._ubicacion is None
        for campo in (self.campo_marca, self.campo_serie):
            campo.setVisible(movil and nueva)
            etiqueta = self._form.labelForField(campo)
            if etiqueta is not None:
                etiqueta.setVisible(movil and nueva)
        codigo = self.campo_codigo.text().strip().upper()
        ayuda = (f"Los ítems se numeran solos: {codigo or 'A1'}-01, {codigo or 'A1'}-02… (un número nunca se "
                 "reutiliza).")
        if movil:
            ayuda += (f" Un móvil tiene su propio activo «vehículo» con el QR {codigo or 'A1'}: al escanearlo se "
                      "abre el panel de la unidad (checklists, preventivos y control de inventario).")
        self.label_ayuda.setText(ayuda)
        valido = bool(codigo) and bool(self.campo_nombre.text().strip()) and codigo[0].isalpha() and codigo.isalnum()
        self.botones.button(QDialogButtonBox.StandardButton.Ok).setEnabled(valido)

    def datos(self) -> dict:
        datos = {
            "codigo": self.campo_codigo.text().strip().upper(),
            "nombre": self.campo_nombre.text().strip(),
            "tipo": self.combo_tipo.currentData(),
            "frecuencia_control": self.combo_frecuencia.currentData(),
            "orden": self.campo_orden.value(),
            "observaciones": self.campo_observaciones.toPlainText().strip(),
        }
        if datos["tipo"] == "MOVIL" and self._ubicacion is None:
            datos["vehiculo"] = {"nombre": datos["nombre"], "marca_modelo": self.campo_marca.text().strip(),
                                 "numero_serie": self.campo_serie.text().strip()}
        return datos


class DialogoUbicaciones(QDialog, _ConTareas):
    """Árbol de la jerarquía con su ABM (solo ADMIN)."""

    def __init__(self, jerarquia: Jerarquia, operador_id: Optional[int], rol: Optional[str], admin: bool,
                 cliente_factory: Callable[[], InventarioCliente] = InventarioCliente,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._init_tareas()
        self._jerarquia = jerarquia
        self._operador_id, self._rol, self._admin = operador_id, rol, admin
        self._cliente_factory = cliente_factory
        self.cambio = False
        self.ultimo_resultado_importacion: Optional[ResultadoImportacion] = None
        self.setWindowTitle("Ubicaciones del inventario")
        self.resize(760, 560)
        layout = QVBoxLayout(self)
        ayuda = QLabel("Ubicación (Autobomba 1 · A1) › Sub-ubicación (Cajón N° 5, Bolso de Trauma) › ítems numerados "
                       "A1-01, A1-02…", self)
        ayuda.setObjectName("ayudaSeccion")
        ayuda.setWordWrap(True)
        layout.addWidget(ayuda)

        self.arbol = QTreeWidget(self)
        self.arbol.setHeaderLabels(["Ubicación / sub-ubicación", "Tipo", "Control", "Ítems"])
        self.arbol.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.arbol.itemSelectionChanged.connect(self._actualizar_botones)
        self.arbol.itemDoubleClicked.connect(lambda *_: self._editar())
        layout.addWidget(self.arbol, 1)

        acciones = QHBoxLayout()
        self.boton_ubicacion = QPushButton("+ Ubicación", self)
        self.boton_ubicacion.setObjectName("botonPrimarioRojo")
        self.boton_ubicacion.clicked.connect(self._nueva_ubicacion)
        self.boton_sub = QPushButton("+ Sub-ubicación", self)
        self.boton_sub.setObjectName("botonLimpiar")
        self.boton_sub.clicked.connect(self._nueva_sub)
        self.boton_editar = QPushButton("✏️ Editar", self)
        self.boton_editar.setObjectName("botonLimpiar")
        self.boton_editar.clicked.connect(self._editar)
        self.boton_baja = QPushButton("⛔ Dar de baja", self)
        self.boton_baja.setObjectName("botonLimpiar")
        self.boton_baja.clicked.connect(self._baja)
        self.boton_importar = QPushButton("📥 Importar Excel", self)
        self.boton_importar.setObjectName("botonLimpiar")
        self.boton_importar.setToolTip("Carga masiva desde la planilla Inventario_General_FireStation.xlsx "
                                       "(hoja «inventario»). Todo o nada: si una fila falla no se importa nada.")
        self.boton_importar.clicked.connect(self._importar_excel)
        for b in (self.boton_ubicacion, self.boton_sub, self.boton_editar, self.boton_baja, self.boton_importar):
            b.setVisible(admin)
            acciones.addWidget(b)
        acciones.addStretch(1)
        if not admin:
            consulta = QLabel("🔒 Modo consulta: solo un Administrador modifica la estructura.", self)
            consulta.setObjectName("ayudaSeccion")
            acciones.addWidget(consulta)
        cerrar = QPushButton("Cerrar", self)
        cerrar.clicked.connect(self.accept)
        acciones.addWidget(cerrar)
        layout.addLayout(acciones)
        self._pintar()

    # -- Árbol ----------------------------------------------------------------------

    def _pintar(self, seleccionar: Optional[str] = None) -> None:
        self.arbol.clear()
        for u in sorted(self._jerarquia.ubicaciones, key=lambda x: (x.orden, x.codigo)):
            if not u.activo:
                continue
            nodo = QTreeWidgetItem([f"{'🚒' if u.es_movil else '📦'} {u.codigo} · {u.nombre}", u.tipo_legible,
                                    FRECUENCIAS_CONTROL.get(u.frecuencia_control, u.frecuencia_control),
                                    str(u.items_activos)])
            nodo.setData(0, Qt.ItemDataRole.UserRole, ("U", u.id))
            self.arbol.addTopLevelItem(nodo)
            for s in self._jerarquia.subs_de(u.id):
                rotulo = f"   {s.nombre}" + (f"  ·  {s.codigo}" if s.codigo else "")
                hijo = QTreeWidgetItem([rotulo, "Sub-ubicación", "", ""])
                if s.codigo:
                    hijo.setToolTip(0, f"QR propio del cajón: {s.codigo} (al escanearlo se abre este cajón)")
                hijo.setData(0, Qt.ItemDataRole.UserRole, ("S", s.id))
                nodo.addChild(hijo)
                if s.id == seleccionar:
                    self.arbol.setCurrentItem(hijo)
            nodo.setExpanded(True)
            if u.id == seleccionar:
                self.arbol.setCurrentItem(nodo)
        self._actualizar_botones()

    def seleccion(self) -> Optional[tuple]:
        nodo = self.arbol.currentItem()
        return nodo.data(0, Qt.ItemDataRole.UserRole) if nodo is not None else None

    def _ubicacion(self, uid: str) -> Optional[Ubicacion]:
        return next((u for u in self._jerarquia.ubicaciones if u.id == uid), None)

    def _sub(self, sid: str) -> Optional[Sububicacion]:
        return next((s for s in self._jerarquia.sububicaciones if s.id == sid), None)

    def _ubicacion_de_seleccion(self) -> Optional[Ubicacion]:
        sel = self.seleccion()
        if sel is None:
            return None
        if sel[0] == "U":
            return self._ubicacion(sel[1])
        sub = self._sub(sel[1])
        return self._ubicacion(sub.ubicacion_id) if sub else None

    def _actualizar_botones(self) -> None:
        hay = self.seleccion() is not None
        self.boton_sub.setEnabled(hay)
        self.boton_editar.setEnabled(hay)
        self.boton_baja.setEnabled(hay)

    # -- ABM ------------------------------------------------------------------------

    def _recargar(self, seleccionar: Optional[str] = None) -> None:
        self.cambio = True
        self._ejecutar(lambda: self._cliente_factory().jerarquia(),
                       lambda j: (setattr(self, "_jerarquia", j), self._pintar(seleccionar)),
                       lambda msg: QMessageBox.warning(self, "No se pudo actualizar", msg))

    def _correr(self, funcion: Callable[[], Any], titulo_error: str, seleccionar: Optional[str] = None) -> None:
        self._ejecutar(funcion, lambda r: self._recargar(getattr(r, "id", None) or seleccionar),
                       lambda msg: QMessageBox.warning(self, titulo_error, msg))

    def _nueva_ubicacion(self) -> None:
        if not self._admin:
            return
        dialogo = DialogoUbicacion(None, self)
        if dialogo.exec() == QDialog.DialogCode.Accepted:
            op, rol, datos = self._operador_id, self._rol, dialogo.datos()
            self._correr(lambda: self._cliente_factory().guardar_ubicacion(op, rol, datos),
                         "No se pudo crear la ubicación")

    # -- Importación masiva desde Excel (solo ADMIN) ----------------------------------

    def _importar_excel(self) -> None:
        if not self._admin:
            return
        ruta, _ = QFileDialog.getOpenFileName(self, "Importar inventario desde Excel", "",
                                              "Planilla de Excel (*.xlsx *.xlsm)")
        if ruta:
            self.importar_archivo(ruta)

    def importar_archivo(self, ruta: str, confirmar: bool = True) -> None:
        """Valida la planilla en la PC, muestra el resumen y, si se confirma, la
        importa en una sola transacción de la base."""
        if not self._admin:
            return
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            plan = leer_planilla(ruta)
        except PlanillaInvalida as exc:
            QApplication.restoreOverrideCursor()
            QMessageBox.warning(self, "La planilla tiene errores",
                                f"No se importó nada. Corregí estas filas y volvé a intentar:\n\n{exc}")
            return
        QApplication.restoreOverrideCursor()
        existentes = [u.nombre for u in self._jerarquia.ubicaciones if u.activo]
        nuevas = set(plan.ubicaciones_nuevas(existentes))
        detalle_nuevas = "\n".join(f"   • {u.nombre} → código {u.codigo} ({TIPOS_UBICACION.get(u.tipo, u.tipo)})"
                                   for u in plan.ubicaciones if u.nombre in nuevas)
        con_codigo = sum(1 for f in plan.filas if f.codigo)
        texto = (f"Archivo: {plan.archivo}\n"
                 f"Ítems a importar: {len(plan.filas)} ({con_codigo} con código de la planilla, "
                 f"{len(plan.filas) - con_codigo} con correlativo automático)\n"
                 f"Ubicaciones nuevas: {len(nuevas)}" + (f"\n{detalle_nuevas}" if detalle_nuevas else "") +
                 f"\nUbicaciones existentes que se completan: {len(plan.nombres_ubicaciones) - len(nuevas)}\n\n"
                 "Es todo o nada: si una fila falla en la base no se importa ninguna. "
                 "La carga queda en el 🕓 Historial a tu nombre. ¿Importar?")
        if confirmar and QMessageBox.question(self, "Importar inventario", texto) != QMessageBox.StandardButton.Yes:
            return
        op, rol = self._operador_id, self._rol
        self.boton_importar.setEnabled(False)

        def listo(r: ResultadoImportacion) -> None:
            self.boton_importar.setEnabled(True)
            self.ultimo_resultado_importacion = r
            QMessageBox.information(
                self, "Importación terminada",
                f"Ubicaciones nuevas creadas: {r.ubicaciones_creadas}\n"
                f"Sub-ubicaciones nuevas: {r.sububicaciones_creadas}\n"
                f"Ítems importados: {r.items_creados}")
            self._recargar()

        def fallo(msg: str) -> None:
            self.boton_importar.setEnabled(True)
            QMessageBox.warning(self, "No se importó nada", msg)

        self._ejecutar(lambda: self._cliente_factory().importar(op, rol, plan), listo, fallo)

    def _nueva_sub(self) -> None:
        u = self._ubicacion_de_seleccion()
        if not self._admin or u is None:
            return
        nombre, ok = QInputDialog.getText(self, "Nueva sub-ubicación",
                                          f"Nombre dentro de {u.codigo} · {u.nombre} (ej. Cajón N° 5, Bolso de Trauma):")
        if ok and nombre.strip():
            op, rol = self._operador_id, self._rol
            orden = (max((s.orden for s in self._jerarquia.subs_de(u.id)), default=0) + 10)
            self._correr(lambda: self._cliente_factory().guardar_sububicacion(
                op, rol, {"ubicacion_id": u.id, "nombre": nombre.strip(), "orden": orden}),
                "No se pudo crear la sub-ubicación")

    def _editar(self) -> None:
        sel = self.seleccion()
        if not self._admin or sel is None:
            return
        op, rol = self._operador_id, self._rol
        if sel[0] == "U":
            u = self._ubicacion(sel[1])
            dialogo = DialogoUbicacion(u, self)
            if u is not None and dialogo.exec() == QDialog.DialogCode.Accepted:
                datos = dialogo.datos()
                self._correr(lambda: self._cliente_factory().guardar_ubicacion(op, rol, datos, u.id),
                             "No se pudo guardar la ubicación")
            return
        s = self._sub(sel[1])
        if s is None:
            return
        nombre, ok = QInputDialog.getText(self, "Renombrar sub-ubicación", "Nombre:", text=s.nombre)
        if ok and nombre.strip() and nombre.strip() != s.nombre:
            self._correr(lambda: self._cliente_factory().guardar_sububicacion(
                op, rol, {"ubicacion_id": s.ubicacion_id, "nombre": nombre.strip(), "orden": s.orden}, s.id),
                "No se pudo renombrar")

    def _baja(self) -> None:
        sel = self.seleccion()
        if not self._admin or sel is None:
            return
        op, rol = self._operador_id, self._rol
        if sel[0] == "U":
            u = self._ubicacion(sel[1])
            if u is None:
                return
            texto = f"Motivo de la baja de {u.codigo} · {u.nombre}:"
            if u.es_movil:
                texto += "\n(el vehículo también queda dado de baja)"
            motivo, ok = QInputDialog.getText(self, "Dar de baja la ubicación", texto)
            if ok and motivo.strip():
                self._correr(lambda: self._cliente_factory().baja_ubicacion(op, rol, u.id, motivo),
                             "No se pudo dar de baja")
            return
        s = self._sub(sel[1])
        if s is None:
            return
        motivo, ok = QInputDialog.getText(self, "Dar de baja la sub-ubicación", f"Motivo de la baja de «{s.nombre}»:")
        if ok and motivo.strip():
            self._correr(lambda: self._cliente_factory().baja_sububicacion(op, rol, s.id, motivo),
                         "No se pudo dar de baja", s.ubicacion_id)


# =============================================================================
# Auditoría
# =============================================================================

class DialogoAuditoria(QDialog):
    def __init__(self, eventos: List[EventoAuditoria], titulo: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(titulo)
        self.resize(1040, 540)
        layout = QVBoxLayout(self)
        ayuda = QLabel("Registro inalterable: cada alta, modificación o baja queda con fecha y hora del servidor, "
                       "operador y huella SHA-256. Nadie puede editarlo ni borrarlo.", self)
        ayuda.setObjectName("ayudaSeccion")
        ayuda.setWordWrap(True)
        layout.addWidget(ayuda)
        self.tabla = _tabla(self, ["Fecha y hora", "Operación", "Registro", "Operador", "Cambios", "Huella"])
        self.tabla.setRowCount(len(eventos))
        nombres_tabla = {"inventario_cuartel": "Ítem", "inventario_ubicaciones": "Ubicación",
                         "inventario_importaciones": "Importación Excel",
                         "inventario_sububicaciones": "Sub-ubicación", "era_cilindros": "Cilindro ERA"}
        for fila, e in enumerate(eventos):
            operador = " · ".join(filter(None, (e.operador, f"Leg. {e.operador_legajo}" if e.operador_legajo else None)))
            valores = (formatear_fecha_hora(e.fecha_hora), e.operacion_legible, nombres_tabla.get(e.tabla, e.tabla),
                       operador or "—", e.resumen(), (e.huella or "")[:12])
            for col, texto in enumerate(valores):
                celda = QTableWidgetItem(texto)
                if col == 4:
                    celda.setToolTip(e.resumen().replace(" · ", "\n"))
                if col == 5 and e.huella:
                    celda.setToolTip(f"SHA-256: {e.huella}")
                self.tabla.setItem(fila, col, celda)
        self.tabla.resizeColumnsToContents()
        self.tabla.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.tabla, 1)
        if not eventos:
            vacio = QLabel("Sin cambios registrados.", self)
            vacio.setObjectName("ayudaSeccion")
            layout.addWidget(vacio)
        botones = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        botones.rejected.connect(self.reject)
        layout.addWidget(botones)


# =============================================================================
# Controles de inventario (hechos desde el celular)
# =============================================================================

class DialogoControles(QDialog, _ConTareas):
    def __init__(self, estados: List[EstadoControl], novedades: List[NovedadInventario],
                 controles: List[ControlInventario],
                 cliente_factory: Callable[[], InventarioCliente] = InventarioCliente,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._init_tareas()
        self._cliente_factory = cliente_factory
        self._controles = controles
        self.setWindowTitle("Controles de inventario")
        self.resize(1040, 580)
        layout = QVBoxLayout(self)
        ayuda = QLabel("Los controles los hace la guardia desde el celular escaneando el QR del móvil: ítem por ítem "
                       "Presente / Falta / Dañado, firmado con legajo + PIN. NO modifican el inventario: las "
                       "novedades quedan acá para que el Administrador las resuelva.", self)
        ayuda.setObjectName("ayudaSeccion")
        ayuda.setWordWrap(True)
        layout.addWidget(ayuda)
        self.pestanas = QTabWidget(self)
        layout.addWidget(self.pestanas, 1)

        # Estado por ubicación
        self.tabla_estado = _tabla(self, ["Ubicación", "Control", "Semáforo", "Último control", "Responsable",
                                          "Resultado", "Ítems"])
        self.tabla_estado.setRowCount(len(estados))
        for fila, e in enumerate(estados):
            self.tabla_estado.setItem(fila, 0, QTableWidgetItem(f"{e.codigo} · {e.nombre}"))
            self.tabla_estado.setItem(fila, 1, QTableWidgetItem(FRECUENCIAS_CONTROL.get(e.frecuencia_control,
                                                                                        e.frecuencia_control)))
            texto = f"{SEMAFOROS.get(e.semaforo, '')} {ESTADOS_CONTROL.get(e.estado, e.estado).upper()}"
            if e.ultimo_control:
                texto += f" · hace {e.dias_transcurridos} d"
            self.tabla_estado.setCellWidget(fila, 2, _celda_chip(texto, TONO_SEMAFORO.get(e.semaforo, "neutro")))
            self.tabla_estado.setItem(fila, 3, QTableWidgetItem(formatear_fecha_hora(e.ultimo_control)
                                                                if e.ultimo_control else "Nunca"))
            self.tabla_estado.setItem(fila, 4, QTableWidgetItem(e.ultimo_responsable or "—"))
            resultado = "—"
            if e.ultimo_control:
                resultado = ("Completo" if not (e.ultimos_faltantes or e.ultimos_danados) else
                             f"{e.ultimos_faltantes} faltante(s) · {e.ultimos_danados} dañado(s)")
            self.tabla_estado.setItem(fila, 5, QTableWidgetItem(resultado))
            self.tabla_estado.setItem(fila, 6, QTableWidgetItem(str(e.items_a_controlar)))
        self.tabla_estado.resizeColumnsToContents()
        _ajustar_columnas_chip(self.tabla_estado, (2,), 160)
        self.pestanas.addTab(self.tabla_estado, "🚦 Estado por ubicación")

        # Novedades
        self.tabla_novedades = _tabla(self, ["Código", "Ítem", "Ubicación", "Novedad", "Observación", "Reportado"])
        self.tabla_novedades.setRowCount(len(novedades))
        for fila, n in enumerate(novedades):
            for col, texto in enumerate((n.codigo_qr, n.nombre, n.ubicacion)):
                self.tabla_novedades.setItem(fila, col, QTableWidgetItem(texto))
            self.tabla_novedades.setCellWidget(fila, 3, _celda_chip(
                ESTADOS_CONTROL_ITEM.get(n.estado, n.estado).upper(), "error" if n.estado == "FALTANTE" else "alerta"))
            self.tabla_novedades.setItem(fila, 4, QTableWidgetItem(n.observacion or ""))
            self.tabla_novedades.setItem(fila, 5, QTableWidgetItem(
                f"{formatear_fecha_hora(n.fecha_hora)} · {n.reportado_por or ''}".strip(" ·")))
        self.tabla_novedades.resizeColumnsToContents()
        _ajustar_columnas_chip(self.tabla_novedades, (3,), 110)
        self.tabla_novedades.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.pestanas.addTab(self.tabla_novedades, f"⚠️ Novedades ({len(novedades)})")

        # Historial
        self.tabla_historial = _tabla(self, ["Fecha y hora", "Ubicación", "Resultado", "Presentes", "Faltantes",
                                             "Dañados", "Firma", "Huella"])
        self.tabla_historial.setRowCount(len(controles))
        for fila, c in enumerate(controles):
            firma = " · ".join(filter(None, (c.firma_nombre, f"Leg. {c.firma_legajo}" if c.firma_legajo else None)))
            valores = (formatear_fecha_hora(c.fecha_hora), c.ubicacion, c.resultado.replace("_", " ").capitalize(),
                       f"{c.presentes}/{c.total_items}", str(c.faltantes), str(c.danados), firma or "—",
                       (c.huella or "")[:12])
            for col, texto in enumerate(valores):
                celda = QTableWidgetItem(texto)
                if col == 0:
                    celda.setData(Qt.ItemDataRole.UserRole, c.id)
                    if c.observaciones:
                        celda.setToolTip(c.observaciones)
                if col == 7 and c.huella:
                    celda.setToolTip(f"SHA-256: {c.huella}")
                self.tabla_historial.setItem(fila, col, celda)
        self.tabla_historial.resizeColumnsToContents()
        self.tabla_historial.cellDoubleClicked.connect(lambda fila, _c: self._detalle(fila))
        self.pestanas.addTab(self.tabla_historial, "📜 Historial (doble clic: detalle)")

        botones = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        botones.rejected.connect(self.reject)
        layout.addWidget(botones)

    def _detalle(self, fila: int) -> None:
        celda = self.tabla_historial.item(fila, 0)
        control_id = celda.data(Qt.ItemDataRole.UserRole) if celda is not None else None
        control = next((c for c in self._controles if c.id == control_id), None)
        if control is None:
            return
        self._ejecutar(lambda: self._cliente_factory().detalle_control(control.id),
                       lambda filas: self._mostrar_detalle(control, filas),
                       lambda msg: QMessageBox.warning(self, "No se pudo leer el detalle", msg))

    def _mostrar_detalle(self, control: ControlInventario, filas: List[dict]) -> None:
        dialogo = QDialog(self)
        dialogo.setWindowTitle(f"Control {control.ubicacion} · {formatear_fecha_hora(control.fecha_hora)}")
        dialogo.resize(820, 520)
        layout = QVBoxLayout(dialogo)
        tabla = _tabla(dialogo, ["Código", "Ítem", "Sub-ubicación", "Cant.", "Estado", "Observación"])
        tabla.setRowCount(len(filas))
        for i, f in enumerate(filas):
            valores = (f.get("codigo_qr") or "", f.get("nombre") or "", f.get("sububicacion") or "",
                       str(f.get("cantidad_esperada") or 1),
                       ESTADOS_CONTROL_ITEM.get(f.get("estado"), f.get("estado") or ""), f.get("observacion") or "")
            for col, texto in enumerate(valores):
                tabla.setItem(i, col, QTableWidgetItem(texto))
        tabla.resizeColumnsToContents()
        tabla.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(tabla, 1)
        botones = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, dialogo)
        botones.rejected.connect(dialogo.reject)
        layout.addWidget(botones)
        dialogo.exec()

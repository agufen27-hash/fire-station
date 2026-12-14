"""
Cilindros ERA en el escritorio (Mantenimiento → 🫁 Cilindros ERA, o la ficha
de un cilindro al escanear su QR).

  * Grilla: código QR, N° de serie, ubicación, presión nominal, prueba
    hidráulica (vigente / por vencer / vencida), última recarga y % de carga.
  * "⛽ Registrar recarga": escanear el QR (o tipear código / N° de serie),
    presión inicial y final. Muestra en vivo el % de la nominal y bloquea
    antes de firmar lo que la base va a rechazar (PH o vida útil vencida,
    fuera de servicio, final < inicial, > 110 % de la nominal). La fecha y
    hora, el legajo del operador y la huella SHA-256 los pone la base.
  * "📜 Recargas": historial inmutable con firma y huella.
  * Alta / edición de cilindros: SOLO ADMIN (2216 PSI por defecto; tubos de
    300 bar en BAR).
"""

from __future__ import annotations

from datetime import date
from typing import Callable, List, Optional

from PySide6.QtCore import QDate, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app.core.roles import ROL_ADMIN, normalizar_rol
from app.services.era_service import (
    BAR,
    ESTADOS_PRUEBA,
    MATERIALES,
    NOMINAL_POR_DEFECTO,
    PSI,
    RANGO_NOMINAL,
    RESULTADOS,
    TONO_PRUEBA,
    UNIDADES,
    Cilindro,
    EraCliente,
    Recarga,
    ResultadoRecarga,
    formatear_presion,
    prever_recarga,
    validar_datos_cilindro,
)
from app.services.inventario_service import Jerarquia
from app.ui import theme
from app.ui.libro_guardia_view import formatear_fecha_hora
from app.ui.mantenimiento_view import _ConTareas, _ajustar_columnas_chip, _celda_chip

FECHA_SIN_DATO = QDate(2000, 1, 1)


def es_admin(rol: Optional[str]) -> bool:
    return normalizar_rol(rol) == ROL_ADMIN


def _campo_fecha(parent: QWidget, valor: Optional[date]) -> QDateEdit:
    """QDateEdit con "Sin dato" (el mínimo) para fechas opcionales."""
    campo = QDateEdit(parent)
    campo.setCalendarPopup(True)
    campo.setDisplayFormat("dd/MM/yyyy")
    campo.setMinimumDate(FECHA_SIN_DATO)
    campo.setSpecialValueText("Sin dato")
    campo.setDate(QDate(valor.year, valor.month, valor.day) if valor else FECHA_SIN_DATO)
    return campo


def _valor_fecha(campo: QDateEdit) -> Optional[str]:
    return None if campo.date() == FECHA_SIN_DATO else campo.date().toString("yyyy-MM-dd")


def _fmt_dia(d: Optional[date]) -> str:
    return d.strftime("%d/%m/%Y") if d else "—"


# =============================================================================
# Recarga
# =============================================================================

class DialogoRecargaEra(QDialog, _ConTareas):
    """Presión inicial / final de un cilindro con previsión en vivo y firma."""

    def __init__(self, cilindro: Cilindro, firmante: str,
                 registrar: Callable[[float, float, str, str], ResultadoRecarga],
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._init_tareas()
        self.cilindro = cilindro
        self._registrar = registrar
        self.resultado: Optional[ResultadoRecarga] = None
        self.setWindowTitle(f"Recarga de cilindro ERA · {cilindro.codigo_qr}")
        self.setMinimumWidth(520)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)

        titulo = QLabel(f"🫁 {cilindro.nombre}", self)
        titulo.setObjectName("tituloSeccion")
        layout.addWidget(titulo)
        datos = QLabel(" · ".join(filter(None, (
            cilindro.codigo_qr, f"Serie {cilindro.numero_serie}", cilindro.ubicacion,
            f"Nominal {cilindro.nominal_legible}",
            f"PH {ESTADOS_PRUEBA.get(cilindro.estado_prueba, '').lower()} ({_fmt_dia(cilindro.vencimiento_prueba_hidraulica)})",
        ))), self)
        datos.setObjectName("ayudaSeccion")
        datos.setWordWrap(True)
        layout.addWidget(datos)

        self.label_bloqueo = QLabel("", self)
        self.label_bloqueo.setWordWrap(True)
        self.label_bloqueo.setObjectName("ayudaSeccion")
        theme.set_tono(self.label_bloqueo, "error")
        layout.addWidget(self.label_bloqueo)

        unidad = UNIDADES.get(cilindro.unidad_presion, cilindro.unidad_presion)
        tope = cilindro.presion_nominal * 1.5
        form = QFormLayout()
        form.setSpacing(10)
        self.campo_inicial = QDoubleSpinBox(self)
        self.campo_final = QDoubleSpinBox(self)
        for campo in (self.campo_inicial, self.campo_final):
            campo.setDecimals(1 if cilindro.unidad_presion == BAR else 0)
            campo.setRange(0, tope)
            campo.setSuffix(f" {unidad}")
            campo.setSingleStep(10 if cilindro.unidad_presion == BAR else 50)
            campo.valueChanged.connect(self._actualizar)
        self.campo_final.setValue(cilindro.presion_nominal)
        self.campo_compresor = QLineEdit(self)
        self.campo_compresor.setPlaceholderText("Compresor / cascada usada (opcional)")
        self.campo_observaciones = QPlainTextEdit(self)
        self.campo_observaciones.setFixedHeight(60)
        form.addRow(theme.etiqueta_requerida("Presión inicial"), self.campo_inicial)
        form.addRow(theme.etiqueta_requerida("Presión final"), self.campo_final)
        form.addRow("Compresor", self.campo_compresor)
        form.addRow("Observaciones", self.campo_observaciones)
        layout.addLayout(form)

        self.barra = QProgressBar(self)
        self.barra.setRange(0, 110)
        self.barra.setTextVisible(True)
        layout.addWidget(self.barra)
        self.label_prevision = QLabel("", self)
        self.label_prevision.setWordWrap(True)
        self.label_prevision.setObjectName("ayudaSeccion")
        layout.addWidget(self.label_prevision)
        firma = QLabel(f"✍️ Firma: {firmante}. Fecha y hora, legajo y huella digital los registra el sistema; "
                       "la recarga queda inalterable.", self)
        firma.setObjectName("ayudaSeccion")
        firma.setWordWrap(True)
        layout.addWidget(firma)

        self.botones = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, self)
        self.boton_firmar = self.botones.button(QDialogButtonBox.StandardButton.Ok)
        self.boton_firmar.setText("✍️ Firmar recarga")
        self.botones.accepted.connect(self._firmar)
        self.botones.rejected.connect(self.reject)
        layout.addWidget(self.botones)
        self._actualizar()

    def _actualizar(self) -> None:
        c = self.cilindro
        bloqueo = c.bloqueo_recarga
        self.label_bloqueo.setText(f"⛔ {bloqueo}" if bloqueo else "")
        self.label_bloqueo.setVisible(bool(bloqueo))
        prev = prever_recarga(self.campo_inicial.value(), self.campo_final.value(), c.presion_nominal,
                              c.unidad_presion)
        self.barra.setValue(int(min(110, max(0, prev.porcentaje))))
        self.barra.setFormat(f"{prev.porcentaje:.1f} % de la nominal")
        if prev.error:
            texto, tono = f"⛔ {prev.error}", "error"
        else:
            texto = f"Resultado: {RESULTADOS[prev.resultado].upper()}"
            if prev.avisos:
                texto += " · " + " ".join(prev.avisos)
            tono = "ok" if prev.resultado == "COMPLETA" and not prev.avisos else "alerta"
        self.label_prevision.setText(texto)
        theme.set_tono(self.label_prevision, tono)
        self.boton_firmar.setEnabled(not bloqueo and prev.error is None)

    def _firmar(self) -> None:
        if not self.boton_firmar.isEnabled():
            return
        self.boton_firmar.setEnabled(False)
        inicial, final = self.campo_inicial.value(), self.campo_final.value()
        compresor, obs = self.campo_compresor.text(), self.campo_observaciones.toPlainText()
        self._ejecutar(lambda: self._registrar(inicial, final, compresor, obs), self._al_registrar, self._al_fallar)

    def _al_registrar(self, resultado: ResultadoRecarga) -> None:
        self.resultado = resultado
        self.accept()

    def _al_fallar(self, mensaje: str) -> None:
        self._actualizar()
        QMessageBox.warning(self, "No se pudo registrar la recarga",
                            f"{mensaje}\n\nLo cargado sigue en el formulario para reintentar.")


def informar_recarga(parent: QWidget, cilindro: Cilindro, r: ResultadoRecarga) -> None:
    if r.encolado:
        from app.ui.estado_nube import texto_encolado

        QMessageBox.information(parent, "Recarga guardada sin conexión",
                                texto_encolado(f"la recarga de {cilindro.codigo_qr}"))
        return
    texto = (f"Recarga de {cilindro.codigo_qr} registrada: {RESULTADOS.get(r.resultado, r.resultado).upper()} "
             f"({r.porcentaje_carga:.1f} % de la nominal).")
    if r.avisos:
        texto += "\n\n⚠️ " + "\n⚠️ ".join(r.avisos)
    if r.huella:
        texto += f"\n\nHuella: {r.huella[:16]}…"
    QMessageBox.information(parent, "Recarga firmada", texto)


# =============================================================================
# Alta / edición (solo ADMIN)
# =============================================================================

class DialogoCilindro(QDialog):
    def __init__(self, jerarquia: Jerarquia, cilindro: Optional[Cilindro] = None,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._jerarquia = jerarquia
        self._cilindro = cilindro
        self.setWindowTitle(f"Editar cilindro {cilindro.codigo_qr}" if cilindro else "Nuevo cilindro ERA")
        self.setMinimumWidth(540)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)
        form = QFormLayout()
        form.setSpacing(10)

        self.campo_serie = QLineEdit(self)
        self.campo_serie.setMaxLength(60)
        self.campo_serie.setPlaceholderText("Identificación única del cilindro (grabada en el tubo)")
        self.campo_nombre = QLineEdit(self)
        self.campo_nombre.setPlaceholderText("Vacío = «Cilindro ERA <serie>»")
        self.campo_marca = QLineEdit(self)
        self.combo_ubicacion = QComboBox(self)
        for u in jerarquia.ubicaciones:
            if u.activo:
                self.combo_ubicacion.addItem(u.etiqueta, u.id)
        self.combo_sub = QComboBox(self)
        self.combo_ubicacion.currentIndexChanged.connect(self._cargar_subs)
        self.combo_unidad = QComboBox(self)
        self.combo_unidad.addItem("PSI (2216 por defecto)", PSI)
        self.combo_unidad.addItem("bar (tubos de 300 bar)", BAR)
        self.campo_nominal = QDoubleSpinBox(self)
        self.campo_nominal.setDecimals(0)
        self.combo_unidad.currentIndexChanged.connect(self._cambio_unidad)
        self.campo_litros = QDoubleSpinBox(self)
        self.campo_litros.setRange(0, 20)
        self.campo_litros.setDecimals(1)
        self.campo_litros.setSuffix(" L")
        self.campo_litros.setSpecialValueText("Sin dato")
        self.combo_material = QComboBox(self)
        self.combo_material.addItem("Sin dato", None)
        for codigo, texto in MATERIALES.items():
            self.combo_material.addItem(texto, codigo)
        self.fecha_fabricacion = _campo_fecha(self, cilindro.fecha_fabricacion if cilindro else None)
        self.fecha_ultima_ph = _campo_fecha(self, cilindro.ultima_prueba_hidraulica if cilindro else None)
        self.fecha_vence_ph = _campo_fecha(self, cilindro.vencimiento_prueba_hidraulica if cilindro else None)
        self.fecha_vida_util = _campo_fecha(self, cilindro.vida_util_hasta if cilindro else None)
        self.campo_observaciones = QPlainTextEdit(self)
        self.campo_observaciones.setFixedHeight(56)

        form.addRow(theme.etiqueta_requerida("N° de serie"), self.campo_serie)
        form.addRow("Nombre", self.campo_nombre)
        form.addRow("Marca / modelo", self.campo_marca)
        form.addRow(theme.etiqueta_requerida("Ubicación"), self.combo_ubicacion)
        form.addRow("Sub-ubicación", self.combo_sub)
        form.addRow(theme.etiqueta_requerida("Unidad de presión"), self.combo_unidad)
        form.addRow(theme.etiqueta_requerida("Presión nominal"), self.campo_nominal)
        form.addRow("Capacidad", self.campo_litros)
        form.addRow("Material", self.combo_material)
        form.addRow("Fabricación", self.fecha_fabricacion)
        form.addRow("Última prueba hidráulica", self.fecha_ultima_ph)
        form.addRow("Vencimiento prueba hidráulica", self.fecha_vence_ph)
        form.addRow("Vida útil hasta", self.fecha_vida_util)
        form.addRow("Observaciones", self.campo_observaciones)
        layout.addLayout(form)
        ayuda = QLabel("El código QR se asigna solo con el correlativo de la ubicación (ej. A1-07). Con la prueba "
                       "hidráulica o la vida útil vencida el cilindro sale de servicio y no se puede recargar.", self)
        ayuda.setObjectName("ayudaSeccion")
        ayuda.setWordWrap(True)
        layout.addWidget(ayuda)
        self.label_error = QLabel("", self)
        self.label_error.setObjectName("ayudaSeccion")
        self.label_error.setWordWrap(True)
        layout.addWidget(self.label_error)

        self.botones = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, self)
        self.botones.button(QDialogButtonBox.StandardButton.Ok).setText("Guardar" if cilindro else "Dar de alta")
        self.botones.accepted.connect(self._aceptar)
        self.botones.rejected.connect(self.reject)
        layout.addWidget(self.botones)

        self._cambio_unidad()
        self._cargar_subs()
        if cilindro is not None:
            self._precargar(cilindro)

    def _cargar_subs(self) -> None:
        actual = self.combo_sub.currentData()
        self.combo_sub.clear()
        self.combo_sub.addItem("— (directo en la ubicación)", None)
        for s in self._jerarquia.subs_de(self.combo_ubicacion.currentData()):
            self.combo_sub.addItem(s.nombre, s.id)
        self.combo_sub.setCurrentIndex(max(0, self.combo_sub.findData(actual)))

    def _cambio_unidad(self) -> None:
        unidad = self.combo_unidad.currentData() or PSI
        minimo, maximo = RANGO_NOMINAL[unidad]
        anterior_por_defecto = self.campo_nominal.value() in NOMINAL_POR_DEFECTO.values() or not self.campo_nominal.value()
        self.campo_nominal.setRange(minimo, maximo)
        self.campo_nominal.setSuffix(f" {UNIDADES[unidad]}")
        if anterior_por_defecto:
            self.campo_nominal.setValue(NOMINAL_POR_DEFECTO[unidad])

    def _precargar(self, c: Cilindro) -> None:
        self.campo_serie.setText(c.numero_serie)
        self.campo_nombre.setText(c.nombre)
        self.campo_marca.setText(c.marca_modelo or "")
        self.combo_ubicacion.setCurrentIndex(max(0, self.combo_ubicacion.findData(c.ubicacion_id)))
        self._cargar_subs()
        self.combo_sub.setCurrentIndex(max(0, self.combo_sub.findData(c.sububicacion_id)))
        self.combo_unidad.setCurrentIndex(max(0, self.combo_unidad.findData(c.unidad_presion)))
        self._cambio_unidad()
        self.campo_nominal.setValue(c.presion_nominal)
        self.campo_litros.setValue(c.capacidad_litros or 0)
        self.combo_material.setCurrentIndex(max(0, self.combo_material.findData(c.material)))
        self.campo_observaciones.setPlainText(c.observaciones or "")

    def datos(self) -> dict:
        datos = {
            "numero_serie": self.campo_serie.text().strip().upper(),
            "nombre": self.campo_nombre.text().strip(),
            "marca_modelo": self.campo_marca.text().strip(),
            "ubicacion_id": self.combo_ubicacion.currentData(),
            "sububicacion_id": self.combo_sub.currentData() or "",
            "unidad_presion": self.combo_unidad.currentData(),
            "presion_nominal": self.campo_nominal.value(),
            "capacidad_litros": self.campo_litros.value() or None,
            "material": self.combo_material.currentData(),
            "fecha_fabricacion": _valor_fecha(self.fecha_fabricacion),
            "ultima_prueba_hidraulica": _valor_fecha(self.fecha_ultima_ph),
            "vencimiento_prueba_hidraulica": _valor_fecha(self.fecha_vence_ph),
            "vida_util_hasta": _valor_fecha(self.fecha_vida_util),
            "observaciones": self.campo_observaciones.toPlainText().strip(),
        }
        if self._cilindro is not None:
            # Editar no renumera: el QR pegado en el tubo sigue valiendo.
            datos["conservar_codigo"] = True
        return datos

    def _aceptar(self) -> None:
        error = validar_datos_cilindro(self.datos())
        if error:
            self.label_error.setText(f"⛔ {error}")
            theme.set_tono(self.label_error, "error")
            return
        self.accept()


# =============================================================================
# Listado
# =============================================================================

COLUMNAS = ["Código QR", "N° de serie", "Ubicación", "Nominal", "Prueba hidráulica", "Vence PH", "Última recarga",
            "Carga", "Estado"]
(COL_CODIGO, COL_SERIE, COL_UBICACION, COL_NOMINAL, COL_PH, COL_VENCE, COL_RECARGA, COL_CARGA,
 COL_ESTADO) = range(9)
TONO_ESTADO = {"OPERATIVO": "ok", "EN_REPARACION": "alerta", "FUERA_DE_SERVICIO": "error"}


class DialogoHistorialRecargas(QDialog):
    def __init__(self, recargas: List[Recarga], titulo: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(titulo)
        self.resize(980, 520)
        layout = QVBoxLayout(self)
        tabla = QTableWidget(len(recargas), 9, self)
        tabla.setHorizontalHeaderLabels(["Fecha y hora", "Cilindro", "Inicial", "Final", "Carga", "Resultado",
                                         "Firma", "Origen", "Huella"])
        tabla.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        tabla.verticalHeader().setVisible(False)
        theme.estilizar_tabla(tabla)
        for fila, r in enumerate(recargas):
            valores = (formatear_fecha_hora(r.fecha_hora), f"{r.codigo_qr} · {r.numero_serie}",
                       formatear_presion(r.presion_inicial, r.unidad_presion),
                       formatear_presion(r.presion_final, r.unidad_presion), f"{r.porcentaje_carga:.1f} %",
                       RESULTADOS.get(r.resultado, r.resultado), r.firma or "—",
                       "📱 Celular" if r.origen == "MOVIL" else "🖥️ Escritorio", (r.huella or "")[:12])
            for col, texto in enumerate(valores):
                celda = QTableWidgetItem(texto)
                if col == 8 and r.huella:
                    celda.setToolTip(f"SHA-256: {r.huella}\nRegistrado en el servidor: "
                                     f"{formatear_fecha_hora(r.registrado_at)}")
                if col == 0 and r.observaciones:
                    celda.setToolTip(r.observaciones)
                tabla.setItem(fila, col, celda)
        tabla.resizeColumnsToContents()
        tabla.horizontalHeader().setSectionResizeMode(6, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(tabla, 1)
        if not recargas:
            vacio = QLabel("Todavía no hay recargas registradas.", self)
            vacio.setObjectName("ayudaSeccion")
            layout.addWidget(vacio)
        botones = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        botones.rejected.connect(self.reject)
        layout.addWidget(botones)


class DialogoCilindrosEra(QDialog, _ConTareas):
    def __init__(self, operador_id: Optional[int], rol: Optional[str], operador_nombre: str,
                 cliente_factory: Callable[[], EraCliente] = EraCliente,
                 jerarquia_factory: Optional[Callable[[], Jerarquia]] = None,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._init_tareas()
        self._operador_id, self._rol, self._operador_nombre = operador_id, rol, operador_nombre
        self._cliente_factory = cliente_factory
        self._jerarquia_factory = jerarquia_factory
        self._cilindros: List[Cilindro] = []
        self.setWindowTitle("Cilindros ERA · recargas y prueba hidráulica")
        self.resize(1100, 600)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)

        cabecera = QHBoxLayout()
        titulo = QLabel("🫁 Cilindros ERA", self)
        titulo.setObjectName("pageTitle")
        cabecera.addWidget(titulo)
        cabecera.addStretch(1)
        self.campo_buscar = QLineEdit(self)
        self.campo_buscar.setPlaceholderText("🔎 Código QR o N° de serie…")
        self.campo_buscar.setClearButtonEnabled(True)
        self.campo_buscar.textChanged.connect(self._pintar)
        self.campo_buscar.returnPressed.connect(self.recargar_por_texto)
        cabecera.addWidget(self.campo_buscar)
        layout.addLayout(cabecera)

        acciones = QHBoxLayout()
        self.boton_recarga = QPushButton("⛽ Registrar recarga", self)
        self.boton_recarga.setObjectName("botonPrimarioRojo")
        self.boton_recarga.clicked.connect(self.recargar_seleccionado)
        self.boton_escanear = QPushButton("🔳 Escanear cilindro", self)
        self.boton_escanear.setObjectName("botonPrimarioAzul")
        self.boton_escanear.setToolTip("Pistola lectora, QR con la cámara o N° de serie a mano")
        self.boton_escanear.clicked.connect(self._escanear)
        self.boton_historial = QPushButton("📜 Recargas", self)
        self.boton_historial.setObjectName("botonLimpiar")
        self.boton_historial.clicked.connect(self._historial)
        self.boton_nuevo = QPushButton("+ Nuevo cilindro", self)
        self.boton_nuevo.setObjectName("botonLimpiar")
        self.boton_nuevo.clicked.connect(lambda: self._editar(None))
        self.boton_editar = QPushButton("✏️ Editar", self)
        self.boton_editar.setObjectName("botonLimpiar")
        self.boton_editar.clicked.connect(lambda: self._editar(self.seleccionado()))
        self.boton_qr = QPushButton("🏷️ QR", self)
        self.boton_qr.setObjectName("botonLimpiar")
        self.boton_qr.setToolTip("Generador de QR de los cilindros (código + N° de serie), en PDF, impresora o PNG")
        self.boton_qr.clicked.connect(self._abrir_generador_qr)
        for b in (self.boton_recarga, self.boton_escanear, self.boton_historial, self.boton_nuevo, self.boton_editar,
                  self.boton_qr):
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            acciones.addWidget(b)
        acciones.addStretch(1)
        self.boton_refrescar = QPushButton("⟳ Actualizar", self)
        self.boton_refrescar.setObjectName("botonHerramienta")
        self.boton_refrescar.clicked.connect(self.refrescar)
        acciones.addWidget(self.boton_refrescar)
        layout.addLayout(acciones)
        self.label_firma = QLabel("", self)
        self.label_firma.setObjectName("ayudaSeccion")
        layout.addWidget(self.label_firma)

        self.tabla = QTableWidget(0, len(COLUMNAS), self)
        self.tabla.setHorizontalHeaderLabels(COLUMNAS)
        self.tabla.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tabla.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tabla.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tabla.verticalHeader().setVisible(False)
        theme.estilizar_tabla(self.tabla)
        self.tabla.itemSelectionChanged.connect(self._actualizar_botones)
        self.tabla.cellDoubleClicked.connect(lambda *_: self.recargar_seleccionado())
        layout.addWidget(self.tabla, 1)
        self.label_vacio = QLabel("", self)
        self.label_vacio.setObjectName("ayudaSeccion")
        self.label_vacio.setWordWrap(True)
        layout.addWidget(self.label_vacio)

        admin = self._operador_id is not None and es_admin(self._rol)
        self.boton_nuevo.setVisible(admin)
        self.boton_editar.setVisible(admin)
        self.label_firma.setText(f"✍️ Las recargas las firma: {operador_nombre}" if operador_id is not None else
                                 "👤 Para registrar recargas identificate con el chip de la barra superior.")
        self._actualizar_botones()

    # -- Datos -------------------------------------------------------------------------

    def refrescar(self) -> None:
        self.boton_refrescar.setEnabled(False)
        self._ejecutar(lambda: self._cliente_factory().cilindros(), self.mostrar, self._al_fallar_carga)

    def mostrar(self, cilindros: List[Cilindro]) -> None:
        self.boton_refrescar.setEnabled(True)
        self._cilindros = cilindros
        self._pintar()

    def _al_fallar_carga(self, mensaje: str) -> None:
        self.boton_refrescar.setEnabled(True)
        self.label_vacio.setText(f"No se pudieron leer los cilindros: {mensaje}")

    def visibles(self) -> List[Cilindro]:
        palabras = self.campo_buscar.text().upper().split()
        return [c for c in self._cilindros
                if all(p in f"{c.codigo_qr} {c.numero_serie} {c.ubicacion} {c.nombre}".upper() for p in palabras)]

    def _pintar(self) -> None:
        visibles = self.visibles()
        self.tabla.setRowCount(len(visibles))
        for fila, c in enumerate(visibles):
            celda = QTableWidgetItem(c.codigo_qr)
            celda.setData(Qt.ItemDataRole.UserRole, c.item_id)
            self.tabla.setItem(fila, COL_CODIGO, celda)
            ultima = (f"{formatear_fecha_hora(c.ultima_recarga)} · {c.ultima_recarga_por or ''}".strip(" ·")
                      if c.ultima_recarga else "Nunca")
            for col, texto in ((COL_SERIE, c.numero_serie), (COL_UBICACION, c.ubicacion),
                               (COL_NOMINAL, c.nominal_legible),
                               (COL_VENCE, _fmt_dia(c.vencimiento_prueba_hidraulica)), (COL_RECARGA, ultima),
                               (COL_CARGA, f"{c.ultimo_porcentaje:.0f} %" if c.ultimo_porcentaje is not None else "—")):
                self.tabla.setItem(fila, col, QTableWidgetItem(texto))
            ph = ESTADOS_PRUEBA.get(c.estado_prueba, c.estado_prueba).upper()
            if c.vida_util_vencida:
                ph += " · VIDA ÚTIL VENCIDA"
            self.tabla.setCellWidget(fila, COL_PH, _celda_chip(
                ph, "error" if c.vida_util_vencida else TONO_PRUEBA.get(c.estado_prueba, "neutro")))
            self.tabla.setCellWidget(fila, COL_ESTADO, _celda_chip(
                ("⚙️ " if c.motivo_estado else "") + c.estado.replace("_", " "), TONO_ESTADO.get(c.estado, "neutro"),
                c.motivo_estado or ""))
        self.tabla.resizeColumnsToContents()
        _ajustar_columnas_chip(self.tabla, (COL_PH, COL_ESTADO))
        self.label_vacio.setText("" if visibles else
                                 ("No hay cilindros cargados." if not self._cilindros else "Ningún cilindro coincide."))
        self._actualizar_botones()

    def seleccionado(self) -> Optional[Cilindro]:
        filas = self.tabla.selectionModel().selectedRows() if self.tabla.selectionModel() else []
        if not filas:
            return None
        item_id = self.tabla.item(filas[0].row(), COL_CODIGO).data(Qt.ItemDataRole.UserRole)
        return next((c for c in self._cilindros if c.item_id == item_id), None)

    def _actualizar_botones(self) -> None:
        c = self.seleccionado()
        self.boton_recarga.setEnabled(self._operador_id is not None and c is not None)
        self.boton_escanear.setEnabled(self._operador_id is not None)
        self.boton_historial.setEnabled(True)
        self.boton_editar.setEnabled(c is not None)

    # -- Recargas ---------------------------------------------------------------------------

    def _buscar_local(self, texto: str) -> Optional[Cilindro]:
        from app.services.qr_service import normalizar_codigo

        crudo = texto.strip().upper()
        codigo = normalizar_codigo(texto) or crudo
        return next((c for c in self._cilindros if c.codigo_qr == codigo or c.numero_serie.upper() == crudo), None)

    def recargar_por_texto(self) -> None:
        texto = self.campo_buscar.text()
        if not texto.strip() or self._operador_id is None:
            return
        cilindro = self._buscar_local(texto)
        if cilindro is None:
            QMessageBox.warning(self, "Cilindro no encontrado",
                                f"No hay ningún cilindro ERA activo con el código o N° de serie «{texto.strip()}».")
            return
        self.abrir_recarga(cilindro)

    def _escanear(self) -> None:
        texto, ok = QInputDialog.getText(self, "Escanear cilindro",
                                         "Escaneá el QR con la pistola o escribí el código / N° de serie:")
        if ok and texto.strip():
            self.campo_buscar.setText(texto.strip())
            self.recargar_por_texto()

    def recargar_seleccionado(self) -> None:
        c = self.seleccionado()
        if c is not None and self._operador_id is not None:
            self.abrir_recarga(c)

    def abrir_recarga(self, cilindro: Cilindro) -> None:
        operador = self._operador_id
        if operador is None:
            return
        dialogo = DialogoRecargaEra(
            cilindro, self._operador_nombre or f"operador {operador}",
            lambda ini, fin, comp, obs: self._cliente_factory().registrar_recarga(
                operador, cilindro.item_id, ini, fin, comp, obs, cilindro=cilindro),
            self)
        if dialogo.exec() == QDialog.DialogCode.Accepted and dialogo.resultado is not None:
            informar_recarga(self, cilindro, dialogo.resultado)
            self.refrescar()

    def _abrir_generador_qr(self) -> None:
        from app.services.qr_service import TIPO_ERA
        from app.ui.qr_generador import abrir_generador_qr

        abrir_generador_qr(self, tipo_inicial=TIPO_ERA)

    def _historial(self) -> None:
        c = self.seleccionado()
        titulo = f"Recargas de {c.codigo_qr} · serie {c.numero_serie}" if c else "Recargas de cilindros ERA"
        item_id = c.item_id if c else None
        self._ejecutar(lambda: self._cliente_factory().recargas(item_id),
                       lambda recargas: DialogoHistorialRecargas(recargas, titulo, self).exec(),
                       lambda msg: QMessageBox.warning(self, "No se pudo leer el historial", msg))

    # -- ABM (solo ADMIN) ----------------------------------------------------------------------

    def _editar(self, cilindro: Optional[Cilindro]) -> None:
        if self._operador_id is None or not es_admin(self._rol) or self._jerarquia_factory is None:
            return
        self._ejecutar(self._jerarquia_factory, lambda j: self._abrir_editor(j, cilindro),
                       lambda msg: QMessageBox.warning(self, "No se pudieron leer las ubicaciones", msg))

    def _abrir_editor(self, jerarquia: Jerarquia, cilindro: Optional[Cilindro]) -> None:
        if not any(u.activo for u in jerarquia.ubicaciones):
            QMessageBox.information(self, "Sin ubicaciones", "Primero creá una ubicación en Inventario → 🗂️ Ubicaciones.")
            return
        dialogo = DialogoCilindro(jerarquia, cilindro, self)
        if dialogo.exec() != QDialog.DialogCode.Accepted:
            return
        operador, rol, datos = self._operador_id, self._rol, dialogo.datos()
        item_id = cilindro.item_id if cilindro else None
        self._ejecutar(lambda: self._cliente_factory().guardar_cilindro(operador, rol, datos, item_id),
                       lambda c: (QMessageBox.information(self, "Cilindro guardado",
                                                          f"Cilindro {c.codigo_qr} · serie {c.numero_serie} guardado."),
                                  self.refrescar()),
                       lambda msg: QMessageBox.warning(self, "No se pudo guardar el cilindro", msg))


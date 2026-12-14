"""
Página "Inventario" del escritorio: ABM de los activos del cuartel en
Supabase (vehículos, herramientas, equipos de protección respiratoria, EPP...).

  * Tarjetas KPI por estado (Total / Operativos / En reparación / Fuera de
    servicio): clic = filtro rápido.
  * Grilla con buscador (nombre, código QR, marca, serie, ubicación) y filtros
    por estado, ubicación y categoría; opción de ver los dados de baja.
  * Gestión (Nuevo / Editar / Dar de baja): SOLO para el rol ADMIN de la
    sesión de operador. Para el resto los controles quedan OCULTOS y se
    muestra la página en modo lectura. `set_operador` la llama MainWindow
    cada vez que cambia la sesión (chip 👤). El servicio y la base vuelven a
    verificar el rol (ver app/services/inventario_service.py).

Jerarquía: Ubicación (Autobomba 1 · A1) › Sub-ubicación (Cajón N° 5) › ítem
con numeración correlativa automática (A1-01, A1-02…). "🗂️ Ubicaciones" abre
el árbol con su ABM (solo ADMIN). "📚 Registros ▾" agrupa el Historial
(auditoría inalterable: quién cambió qué y cuándo) y los Controles de
inventario hechos desde el celular, que NUNCA modifican el stock: dejan
novedades para que el ADMIN las resuelva desde acá.

Códigos QR: miniatura en la grilla y el menú "🏷️ QR ▾": Ver QR del ítem
(guardar / imprimir la etiqueta), Etiquetas de la grilla (PDF A4 con los ítems
filtrados) y el Generador de QR (unidades, cajones, ítems y cilindros ERA:
app/ui/qr_generador.py). "📋 Ficha" / "🔳 Escanear" abren la ficha del activo
en Mantenimiento (señal `ficha_solicitada`, la conecta MainWindow).

"📊 Excel ▾" (SOLO ADMIN: el resto no lo ve): descargar la plantilla
plantilla_inventario_fire_station.xlsx e importar desde Excel (todo o nada).

Los textos de la barra son cortos y las acciones secundarias van en menús
desplegables para que nada se corte con "…" en pantallas de 1366 px.

Toda llamada a la nube corre en un TareaSupabase (QThread).
"""

from __future__ import annotations

from typing import Any, Callable, List, Optional, Set

from PySide6.QtCore import QSize, QTimer, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app.core.roles import ROL_ADMIN, normalizar_rol
from app.services.inventario_service import (
    CATEGORIAS,
    ESTADO_EN_REPARACION,
    ESTADO_FUERA_DE_SERVICIO,
    ESTADO_OPERATIVO,
    ESTADOS,
    InventarioCliente,
    ItemInventario,
    Jerarquia,
)
from app.services.supabase_client import SupabaseConfigError, cargar_credenciales
from app.ui import theme
from app.ui.libro_guardia_view import DialogoCredencialesSupabase, _crear_chip, formatear_fecha_hora
from app.ui.qr_etiquetas import DialogoQrActivo, activos_para_etiquetas, exportar_etiquetas, qr_icono
from app.ui.widgets import TarjetaKPI
from app.workers.supabase_tarea import TareaSupabase

INTERVALO_REFRESCO_MS = 2 * 60 * 1000
COLUMNAS = ["Código QR", "Nombre", "Categoría", "Ubicación", "Estado", "Marca / Modelo", "N° de serie",
            "Última modificación", "Cant."]
COL_CODIGO, COL_NOMBRE, COL_CATEGORIA, COL_UBICACION, COL_ESTADO, COL_MARCA, COL_SERIE, COL_MODIF, COL_CANTIDAD = range(9)
ANCHO_MIN_ESTADO = 140
TODOS = "__todos__"

TONO_ESTADO = {ESTADO_OPERATIVO: "ok", ESTADO_EN_REPARACION: "alerta", ESTADO_FUERA_DE_SERVICIO: "error"}


def es_admin(rol: Optional[str]) -> bool:
    return normalizar_rol(rol) == ROL_ADMIN


# =============================================================================
# Diálogo de alta / edición
# =============================================================================

class DialogoItemInventario(QDialog):
    """Alta / edición de un ítem: ubicación y sub-ubicación de la jerarquía,
    código correlativo automático (A1-23) y cantidad."""

    def __init__(self, jerarquia: Jerarquia, item: Optional[ItemInventario] = None,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._jerarquia = jerarquia
        self._item = item
        self.setWindowTitle("Editar ítem del inventario" if item else "Nuevo ítem del inventario")
        self.setMinimumWidth(540)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)

        titulo = QLabel(f"Editar: {item.codigo_qr} · {item.nombre}" if item else "Alta de un activo del cuartel", self)
        titulo.setObjectName("tituloSeccion")
        layout.addWidget(titulo)

        form = QFormLayout()
        form.setSpacing(10)
        self.combo_ubicacion = QComboBox(self)
        for u in jerarquia.ubicaciones:
            if u.activo:
                self.combo_ubicacion.addItem(f"{'🚒' if u.es_movil else '📦'} {u.etiqueta}", u.id)
        self.combo_sub = QComboBox(self)
        self.campo_codigo = QLineEdit(self)
        self.campo_codigo.setMaxLength(40)
        self.campo_nombre = QLineEdit(self)
        self.campo_nombre.setMaxLength(120)
        self.campo_nombre.setPlaceholderText("Ej. Tijera de corte hidráulica")
        self.combo_categoria = QComboBox(self)
        for codigo, texto in CATEGORIAS.items():
            self.combo_categoria.addItem(texto, codigo)
        self.campo_cantidad = QSpinBox(self)
        self.campo_cantidad.setRange(1, 9999)
        self.campo_cantidad.setToolTip("Unidades bajo este mismo número (ej. 10 vendas). El control las verifica juntas.")
        self.combo_estado = QComboBox(self)
        for codigo, texto in ESTADOS.items():
            self.combo_estado.addItem(texto, codigo)
        self.campo_marca = QLineEdit(self)
        self.campo_serie = QLineEdit(self)
        self.campo_observaciones = QPlainTextEdit(self)
        self.campo_observaciones.setFixedHeight(70)
        self.check_conservar = QCheckBox("Conservar el código actual al mover (no renumerar)", self)
        self.check_conservar.setVisible(False)

        form.addRow(theme.etiqueta_requerida("Ubicación"), self.combo_ubicacion)
        form.addRow("Sub-ubicación", self.combo_sub)
        form.addRow("Código QR", self.campo_codigo)
        form.addRow("", self.check_conservar)
        form.addRow(theme.etiqueta_requerida("Nombre"), self.campo_nombre)
        form.addRow(theme.etiqueta_requerida("Categoría"), self.combo_categoria)
        form.addRow(theme.etiqueta_requerida("Cantidad"), self.campo_cantidad)
        form.addRow(theme.etiqueta_requerida("Estado"), self.combo_estado)
        form.addRow("Marca / Modelo", self.campo_marca)
        form.addRow("N° de serie", self.campo_serie)
        form.addRow("Observaciones", self.campo_observaciones)
        layout.addLayout(form)
        self.label_ayuda = QLabel("", self)
        self.label_ayuda.setObjectName("ayudaSeccion")
        self.label_ayuda.setWordWrap(True)
        layout.addWidget(self.label_ayuda)

        self.botones = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, self)
        self.botones.button(QDialogButtonBox.StandardButton.Ok).setText("Guardar cambios" if item else "Dar de alta")
        self.botones.accepted.connect(self.accept)
        self.botones.rejected.connect(self.reject)
        layout.addWidget(self.botones)

        self.combo_ubicacion.currentIndexChanged.connect(self._cambio_ubicacion)
        if item is not None:
            self._precargar(item)
        self._cambio_ubicacion()
        self.campo_nombre.textChanged.connect(self._validar)
        self._validar()

    def _ubicacion(self):
        uid = self.combo_ubicacion.currentData()
        return next((u for u in self._jerarquia.ubicaciones if u.id == uid), None)

    def _cambio_ubicacion(self) -> None:
        actual = self.combo_sub.currentData()
        self.combo_sub.clear()
        self.combo_sub.addItem("— (directo en la ubicación)", None)
        for s in self._jerarquia.subs_de(self.combo_ubicacion.currentData()):
            self.combo_sub.addItem(s.nombre, s.id)
        self.combo_sub.setCurrentIndex(max(0, self.combo_sub.findData(actual)))
        u = self._ubicacion()
        prefijo = u.codigo if u else "A1"
        proximo = f"{prefijo}-{(u.ultimo_correlativo if u else 0) + 1:02d}"
        movido = self._item is not None and u is not None and u.id != self._item.ubicacion_id
        self.check_conservar.setVisible(movido)
        if self._item is None:
            self.campo_codigo.setPlaceholderText(f"Automático: {proximo}")
            self.label_ayuda.setText(f"El código se asigna solo ({proximo}); escribilo solo si el ítem ya tiene una "
                                     "etiqueta pegada con otro código.")
        elif movido:
            self.label_ayuda.setText(f"Al moverlo a {u.etiqueta} toma el próximo número ({proximo}) y hay que "
                                     "reimprimir la etiqueta, salvo que marques «Conservar el código».")
        else:
            self.label_ayuda.setText("")
        self._validar()

    def _precargar(self, item: ItemInventario) -> None:
        self.combo_ubicacion.setCurrentIndex(max(0, self.combo_ubicacion.findData(item.ubicacion_id)))
        self._cambio_ubicacion()
        self.combo_sub.setCurrentIndex(max(0, self.combo_sub.findData(item.sububicacion_id)))
        self.campo_codigo.setText(item.codigo_qr)
        self.campo_codigo.setReadOnly(True)
        self.campo_codigo.setToolTip("El código no se edita: identifica la etiqueta pegada en el ítem.")
        self.campo_nombre.setText(item.nombre)
        self.combo_categoria.setCurrentIndex(max(0, self.combo_categoria.findData(item.categoria)))
        self.campo_cantidad.setValue(max(1, item.cantidad))
        self.combo_estado.setCurrentIndex(max(0, self.combo_estado.findData(item.estado)))
        self.campo_marca.setText(item.marca_modelo or "")
        self.campo_serie.setText(item.numero_serie or "")
        self.campo_observaciones.setPlainText(item.observaciones or "")
        if item.es_vehiculo_de_movil:
            # El vehículo de un móvil ES la ubicación: no se mueve ni cambia de categoría.
            for w in (self.combo_ubicacion, self.combo_sub, self.combo_categoria, self.campo_cantidad):
                w.setEnabled(False)

    def _validar(self) -> None:
        self.botones.button(QDialogButtonBox.StandardButton.Ok).setEnabled(
            bool(self.campo_nombre.text().strip()) and self.combo_ubicacion.currentData() is not None)

    def datos(self) -> dict:
        datos = {
            "nombre": self.campo_nombre.text().strip(),
            "categoria": self.combo_categoria.currentData(),
            "ubicacion_id": self.combo_ubicacion.currentData(),
            "sububicacion_id": self.combo_sub.currentData() or "",
            "cantidad": self.campo_cantidad.value(),
            "estado": self.combo_estado.currentData(),
            "marca_modelo": self.campo_marca.text().strip(),
            "numero_serie": self.campo_serie.text().strip(),
            "observaciones": self.campo_observaciones.toPlainText().strip(),
        }
        if self._item is None:
            codigo = self.campo_codigo.text().strip().upper()
            if codigo:
                datos["codigo_qr"] = codigo
        elif not self.check_conservar.isHidden() and self.check_conservar.isChecked():
            datos["conservar_codigo"] = True
        return datos


# =============================================================================
# Página
# =============================================================================

class PaginaInventario(QWidget):
    # Código QR del activo cuya ficha (con checklists) hay que abrir.
    ficha_solicitada = Signal(str)
    escaneo_solicitado = Signal()

    def __init__(self, parent: Optional[QWidget] = None,
                 cliente_factory: Callable[[], InventarioCliente] = InventarioCliente) -> None:
        super().__init__(parent)
        self._cliente_factory = cliente_factory
        self._items: List[ItemInventario] = []
        self._jerarquia: Jerarquia = Jerarquia([], [], [])
        self._tareas: Set[TareaSupabase] = set()
        self._cargando = False
        self._operador_id: Optional[int] = None
        self._rol: Optional[str] = None
        self._sin_credenciales = False
        self._aviso_pendiente: Optional[str] = None
        self._seleccionar_tras_carga: Optional[str] = None
        # Lugar escaneado (cajón A1-S01 o ubicación): (ubicacion_id, sububicacion_id, rótulo).
        self._filtro_lugar: Optional[tuple] = None

        self._timer = QTimer(self)
        self._timer.setInterval(INTERVALO_REFRESCO_MS)
        self._timer.timeout.connect(self.refrescar)
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._esperar_tareas)

        self._construir()
        self.set_operador(None, None)

    # -- Construcción ------------------------------------------------------------

    def _construir(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(16)

        cabecera = QHBoxLayout()
        textos = QVBoxLayout()
        textos.setSpacing(2)
        titulo = QLabel("Inventario del Cuartel", self)
        titulo.setObjectName("pageTitle")
        subtitulo = QLabel("Vehículos, herramientas, equipos de protección respiratoria y demás activos.", self)
        subtitulo.setObjectName("pageSubtitle")
        textos.addWidget(titulo)
        textos.addWidget(subtitulo)
        cabecera.addLayout(textos, 1)
        self.chip_rol = _crear_chip("", "neutro", self)
        cabecera.addWidget(self.chip_rol, 0, Qt.AlignmentFlag.AlignVCenter)
        self.chip_sync = _crear_chip("☁️ Sin sincronizar", "neutro", self)
        cabecera.addWidget(self.chip_sync, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(cabecera)

        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        self.tarjeta_total = TarjetaKPI("Activos", "📦", self)
        self.tarjeta_operativos = TarjetaKPI("Operativos", "✅", self)
        self.tarjeta_reparacion = TarjetaKPI("En reparación", "🔧", self)
        self.tarjeta_fuera = TarjetaKPI("Fuera de servicio", "⛔", self)
        for i, (tarjeta, estado) in enumerate(((self.tarjeta_total, TODOS),
                                               (self.tarjeta_operativos, ESTADO_OPERATIVO),
                                               (self.tarjeta_reparacion, ESTADO_EN_REPARACION),
                                               (self.tarjeta_fuera, ESTADO_FUERA_DE_SERVICIO))):
            tarjeta.clicked.connect(lambda e=estado: self._filtrar_estado(e))
            grid.addWidget(tarjeta, 0, i)
        layout.addLayout(grid)
        layout.addWidget(self._crear_tarjeta_grilla(), 1)

    def _crear_tarjeta_grilla(self) -> QFrame:
        marco = QFrame(self)
        marco.setObjectName("seccionFormulario")
        layout_marco = QVBoxLayout(marco)
        layout_marco.setContentsMargins(0, 0, 0, 0)
        layout_marco.setSpacing(0)

        cabecera = QFrame(marco)
        cabecera.setObjectName("cabeceraSeccion")
        fila = QHBoxLayout(cabecera)
        fila.setContentsMargins(16, 10, 16, 10)
        fila.setSpacing(10)
        etiqueta = QLabel("ACTIVOS DEL CUARTEL", cabecera)
        etiqueta.setObjectName("tituloSeccion")
        fila.addWidget(etiqueta)
        self.label_cantidad = QLabel("", cabecera)
        self.label_cantidad.setObjectName("ayudaSeccion")
        fila.addWidget(self.label_cantidad)
        fila.addStretch(1)
        self.campo_buscar = QLineEdit(cabecera)
        self.campo_buscar.setPlaceholderText("🔎 Buscar nombre, código QR, marca o serie…")
        self.campo_buscar.setClearButtonEnabled(True)
        self.campo_buscar.setMinimumWidth(240)
        self.campo_buscar.textChanged.connect(self._pintar_tabla)
        fila.addWidget(self.campo_buscar)
        self.combo_estado = QComboBox(cabecera)
        self.combo_estado.addItem("Todos los estados", TODOS)
        for codigo, texto in ESTADOS.items():
            self.combo_estado.addItem(texto, codigo)
        self.combo_ubicacion = QComboBox(cabecera)
        self.combo_ubicacion.addItem("Todas las ubicaciones", TODOS)
        self.combo_categoria = QComboBox(cabecera)
        self.combo_categoria.addItem("Todas las categorías", TODOS)
        for codigo, texto in CATEGORIAS.items():
            self.combo_categoria.addItem(texto, codigo)
        for combo in (self.combo_estado, self.combo_ubicacion, self.combo_categoria):
            combo.currentIndexChanged.connect(self._pintar_tabla)
            fila.addWidget(combo)
        layout_marco.addWidget(cabecera)

        contenido = QWidget(marco)
        layout_contenido = QVBoxLayout(contenido)
        layout_contenido.setContentsMargins(16, 14, 16, 16)
        layout_contenido.setSpacing(12)

        acciones = QHBoxLayout()
        acciones.setSpacing(10)
        self.boton_nuevo = QPushButton("+ Nuevo ítem", contenido)
        self.boton_nuevo.setObjectName("botonPrimarioRojo")
        self.boton_nuevo.clicked.connect(self._nuevo)
        self.boton_editar = QPushButton("✏️ Editar", contenido)
        self.boton_editar.setObjectName("botonPrimarioAzul")
        self.boton_editar.clicked.connect(self._editar)
        self.boton_baja = QPushButton("⛔ Dar de baja", contenido)
        self.boton_baja.setObjectName("botonLimpiar")
        self.boton_baja.clicked.connect(self._dar_de_baja)
        self.boton_ubicaciones = QPushButton("🗂️ Ubicaciones", contenido)
        self.boton_ubicaciones.setObjectName("botonLimpiar")
        self.boton_ubicaciones.setToolTip("Ubicaciones y sub-ubicaciones (móviles, cajones, bolsos…)")
        self.boton_ubicaciones.clicked.connect(self._abrir_ubicaciones)
        self.label_solo_lectura = QLabel(
            "🔒 Modo consulta. Para dar de alta, editar o dar de baja, identificate como Administrador "
            "(chip 👤 de la barra superior).", contenido)
        self.label_solo_lectura.setObjectName("ayudaSeccion")
        self.label_solo_lectura.setWordWrap(True)
        self.check_bajas = QCheckBox("Ver bajas", contenido)
        self.check_bajas.setToolTip("Mostrar también los ítems dados de baja")
        self.check_bajas.toggled.connect(lambda _=False: self.refrescar())
        self.boton_configurar = QPushButton("🔑 Conexión", contenido)
        self.boton_configurar.setObjectName("botonPrimarioAzul")
        self.boton_configurar.setToolTip("Configurar la conexión con la nube de esta PC")
        self.boton_configurar.setVisible(False)
        self.boton_configurar.clicked.connect(self._configurar_conexion)
        self.boton_refrescar = QPushButton("⟳", contenido)
        self.boton_refrescar.setObjectName("botonHerramienta")
        self.boton_refrescar.setToolTip("Actualizar desde la nube")
        self.boton_refrescar.clicked.connect(self.refrescar)
        for boton in (self.boton_nuevo, self.boton_editar, self.boton_baja):
            boton.setCursor(Qt.CursorShape.PointingHandCursor)
            acciones.addWidget(boton)
        self.boton_ficha = QPushButton("📋 Ficha", contenido)
        self.boton_ficha.setObjectName("botonLimpiar")
        self.boton_ficha.setToolTip("Ficha del ítem con sus checklists de mantenimiento")
        self.boton_ficha.clicked.connect(self._pedir_ficha)
        self.boton_escanear = QPushButton("🔳 Escanear", contenido)
        self.boton_escanear.setObjectName("botonHerramienta")
        self.boton_escanear.setToolTip("Pistola lectora, código a mano o cámara (Ctrl+K)")
        self.boton_escanear.clicked.connect(self.escaneo_solicitado.emit)

        # Subsecciones en menús desplegables: la barra no se satura ni corta textos.
        self.boton_menu_qr, menu_qr = _boton_menu("🏷️ QR ▾", contenido)
        self.accion_qr = menu_qr.addAction("🔳 Ver QR del ítem", self._ver_qr)
        self.accion_etiquetas = menu_qr.addAction("🏷️ Etiquetas de la grilla (PDF)", self._exportar_etiquetas)
        self.accion_etiquetas.setToolTip("PDF A4 con las etiquetas de los ítems que muestra la grilla")
        menu_qr.addSeparator()
        self.accion_generador_qr = menu_qr.addAction("🧾 Generador de QR…", self._abrir_generador_qr)
        self.boton_menu_registros, menu_registros = _boton_menu("📚 Registros ▾", contenido)
        self.accion_auditoria = menu_registros.addAction("🕓 Historial de cambios", self._abrir_auditoria)
        self.accion_controles = menu_registros.addAction("📋 Controles desde el celular", self._abrir_controles)
        # Excel masivo: SOLO ADMIN (el botón ni se ve para el resto).
        self.boton_menu_excel, menu_excel = _boton_menu("📊 Excel ▾", contenido)
        self.boton_menu_excel.setToolTip("Carga masiva del inventario (solo Administrador)")
        self.accion_plantilla_excel = menu_excel.addAction("⬇️ Descargar plantilla", self._descargar_plantilla_excel)
        self.accion_importar_excel = menu_excel.addAction("📥 Importar desde Excel…", self._importar_excel)
        for boton in (self.boton_ficha, self.boton_menu_qr, self.boton_ubicaciones, self.boton_menu_registros,
                      self.boton_menu_excel):
            boton.setCursor(Qt.CursorShape.PointingHandCursor)
            acciones.addWidget(boton)
        acciones.addStretch(1)
        acciones.addWidget(self.check_bajas)
        acciones.addWidget(self.boton_configurar)
        acciones.addWidget(self.boton_escanear)
        acciones.addWidget(self.boton_refrescar)
        layout_contenido.addLayout(acciones)
        self.boton_filtro_lugar = QPushButton("", contenido)
        self.boton_filtro_lugar.setObjectName("botonHerramienta")
        self.boton_filtro_lugar.setToolTip("Mostrando solo el lugar escaneado. Clic para ver todo el inventario.")
        self.boton_filtro_lugar.setVisible(False)
        self.boton_filtro_lugar.clicked.connect(self.quitar_filtro_lugar)
        layout_contenido.addWidget(self.boton_filtro_lugar, 0, Qt.AlignmentFlag.AlignLeft)
        layout_contenido.addWidget(self.label_solo_lectura)

        self.tabla = QTableWidget(contenido)
        self.tabla.setColumnCount(len(COLUMNAS))
        self.tabla.setHorizontalHeaderLabels(COLUMNAS)
        self.tabla.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tabla.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tabla.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tabla.verticalHeader().setVisible(False)
        cab = self.tabla.horizontalHeader()
        cab.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        cab.setSectionResizeMode(COL_NOMBRE, QHeaderView.ResizeMode.Stretch)
        cab.setSectionResizeMode(COL_ESTADO, QHeaderView.ResizeMode.Fixed)
        theme.estilizar_tabla(self.tabla)
        self.tabla.itemSelectionChanged.connect(self._actualizar_botones)
        self.tabla.setIconSize(QSize(30, 30))
        # Doble clic: el Administrador edita; el resto abre la ficha con los checklists.
        self.tabla.cellDoubleClicked.connect(lambda *_: self._editar() if self.puede_editar else self._pedir_ficha())
        layout_contenido.addWidget(self.tabla, 1)

        self.label_vacio = QLabel("", contenido)
        self.label_vacio.setObjectName("ayudaSeccion")
        self.label_vacio.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.label_vacio.setVisible(False)
        layout_contenido.addWidget(self.label_vacio)
        layout_marco.addWidget(contenido, 1)
        return marco

    # -- Permisos -----------------------------------------------------------------

    @property
    def puede_editar(self) -> bool:
        return self._operador_id is not None and es_admin(self._rol)

    def set_operador(self, operador_id: Optional[int], rol: Optional[str]) -> None:
        """Sesión de operador actual (MainWindow._aplicar_permisos)."""
        self._operador_id, self._rol = operador_id, rol
        admin = self.puede_editar
        for boton in (self.boton_nuevo, self.boton_editar, self.boton_baja, self.boton_menu_excel):
            boton.setVisible(admin)
        for accion in (self.accion_plantilla_excel, self.accion_importar_excel):
            accion.setEnabled(admin)
        self.label_solo_lectura.setVisible(not admin)
        if admin:
            self.chip_rol.setText("🛠️ Edición habilitada · Administrador")
            theme.set_tono(self.chip_rol, "ok")
        else:
            self.chip_rol.setText("🔒 Solo lectura")
            theme.set_tono(self.chip_rol, "neutro")
        self.chip_rol.setMinimumWidth(self.chip_rol.sizeHint().width())
        self._actualizar_botones()

    # -- Ciclo de vida ------------------------------------------------------------

    def showEvent(self, event) -> None:  # noqa: N802 - override de Qt
        super().showEvent(event)
        if not self._sin_credenciales:
            self._timer.start()

    def hideEvent(self, event) -> None:  # noqa: N802 - override de Qt
        super().hideEvent(event)
        self._timer.stop()

    def _esperar_tareas(self) -> None:
        for tarea in list(self._tareas):
            tarea.wait(5000)

    def _ejecutar(self, funcion: Callable[[], Any], al_terminar: Callable[[Any], None],
                  al_fallar: Callable[[str], None]) -> None:
        tarea = TareaSupabase(funcion, self)
        self._tareas.add(tarea)
        tarea.terminado.connect(al_terminar)
        tarea.error.connect(al_fallar)
        tarea.finished.connect(lambda t=tarea: (self._tareas.discard(t), t.deleteLater()))
        tarea.start()

    # -- Carga ----------------------------------------------------------------------

    def _faltan_credenciales(self) -> Optional[str]:
        if self._cliente_factory is not InventarioCliente:
            return None
        try:
            cargar_credenciales()
        except SupabaseConfigError as e:
            return str(e)
        return None

    def refrescar(self) -> None:
        if self._cargando:
            return
        faltan = self._faltan_credenciales()
        self._sin_credenciales = bool(faltan)
        self.boton_configurar.setVisible(bool(faltan))
        if faltan:
            self._timer.stop()
            self._set_chip("🔑 Conexión sin configurar", "alerta", faltan)
            self.label_vacio.setText("Esta PC todavía no tiene la conexión con la nube.\n"
                                     "Tocá \"🔑 Configurar conexión\" y pegá la service key de Supabase.")
            self.label_vacio.setVisible(True)
            return
        self._cargando = True
        self.boton_refrescar.setEnabled(False)
        self._set_chip("☁️ Sincronizando…", "neutro")
        incluir_bajas = self.check_bajas.isChecked()

        def cargar():
            cliente = self._cliente_factory()
            if hasattr(cliente, "jerarquia"):
                return cliente.jerarquia(incluir_bajas)
            return cliente.listar(incluir_bajas)

        self._ejecutar(cargar, self._al_cargar, self._al_fallar_carga)

    def _configurar_conexion(self) -> None:
        if DialogoCredencialesSupabase(self).exec() == QDialog.DialogCode.Accepted:
            self.refrescar()

    def _al_cargar(self, datos) -> None:
        """`datos`: Jerarquia (ubicaciones + sub-ubicaciones + ítems) o una lista de ítems."""
        self._cargando = False
        self.boton_refrescar.setEnabled(True)
        if isinstance(datos, Jerarquia):
            self._jerarquia = datos
            items = datos.items
        else:
            items = list(datos)
            self._jerarquia = Jerarquia(self._jerarquia.ubicaciones, self._jerarquia.sububicaciones, items)
        self._items = items
        self._actualizar_kpis()
        self._actualizar_combo_ubicaciones()
        self._pintar_tabla()
        if self._seleccionar_tras_carga:
            self._seleccionar(self._seleccionar_tras_carga)
            self._seleccionar_tras_carga = None
        if self._aviso_pendiente:
            self._set_chip("✅ " + self._aviso_pendiente, "ok")
            self._aviso_pendiente = None
        else:
            from app.ui.estado_nube import chip_tras_carga

            self._set_chip(*chip_tras_carga())

    def _al_fallar_carga(self, mensaje: str) -> None:
        self._cargando = False
        self.boton_refrescar.setEnabled(True)
        self._set_chip("☁️ Sin conexión", "error", mensaje)
        if not self._items:
            self.label_vacio.setText(f"No se pudo leer el inventario de la nube.\n{mensaje}")
            self.label_vacio.setVisible(True)

    def _set_chip(self, texto: str, tono: str, tooltip: str = "") -> None:
        self.chip_sync.setText(texto)
        self.chip_sync.setToolTip(tooltip)
        theme.set_tono(self.chip_sync, tono)
        self.chip_sync.setMinimumWidth(self.chip_sync.sizeHint().width())

    def _actualizar_kpis(self) -> None:
        activos = [i for i in self._items if i.activo]
        self.tarjeta_total.set_valor(str(len(activos)))
        for tarjeta, estado in ((self.tarjeta_operativos, ESTADO_OPERATIVO),
                                (self.tarjeta_reparacion, ESTADO_EN_REPARACION),
                                (self.tarjeta_fuera, ESTADO_FUERA_DE_SERVICIO)):
            tarjeta.set_valor(str(sum(1 for i in activos if i.estado == estado)))

    def ubicaciones(self) -> List[tuple]:
        """(clave, texto) para el filtro: por ubicación de la jerarquía, o por el
        texto legado si un ítem todavía no la tiene."""
        vistas, opciones = set(), []
        for u in self._jerarquia.ubicaciones:
            if u.activo:
                opciones.append((u.id, u.etiqueta))
                vistas.add(u.id)
        for i in self._items:
            clave = _clave_ubicacion(i)
            if clave and clave not in vistas:
                vistas.add(clave)
                opciones.append((clave, i.ubicacion))
        return opciones

    def _actualizar_combo_ubicaciones(self) -> None:
        actual = self.combo_ubicacion.currentData()
        self.combo_ubicacion.blockSignals(True)
        self.combo_ubicacion.clear()
        self.combo_ubicacion.addItem("Todas las ubicaciones", TODOS)
        for clave, texto in self.ubicaciones():
            self.combo_ubicacion.addItem(texto, clave)
        self.combo_ubicacion.setCurrentIndex(max(0, self.combo_ubicacion.findData(actual)))
        self.combo_ubicacion.blockSignals(False)

    # -- Grilla -----------------------------------------------------------------------

    def _filtrar_estado(self, estado: str) -> None:
        self.combo_estado.setCurrentIndex(max(0, self.combo_estado.findData(estado)))

    def items_visibles(self) -> List[ItemInventario]:
        estado = self.combo_estado.currentData()
        ubicacion = self.combo_ubicacion.currentData()
        categoria = self.combo_categoria.currentData()
        palabras = self.campo_buscar.text().lower().split()

        lugar = self._filtro_lugar

        def coincide(i: ItemInventario) -> bool:
            if lugar is not None and (i.ubicacion_id != lugar[0] or (lugar[1] and i.sububicacion_id != lugar[1])):
                return False
            if estado not in (None, TODOS) and i.estado != estado:
                return False
            if ubicacion not in (None, TODOS) and _clave_ubicacion(i) != ubicacion:
                return False
            if categoria not in (None, TODOS) and i.categoria != categoria:
                return False
            texto = " ".join(filter(None, (i.nombre, i.codigo_qr, i.marca_modelo, i.numero_serie,
                                           i.ubicacion, i.categoria_legible))).lower()
            return all(p in texto for p in palabras)

        return [i for i in self._items if coincide(i)]

    # -- Lugar escaneado (cajón / ubicación) ------------------------------------------

    def mostrar_lugar(self, ubicacion_id: str, sububicacion_id: Optional[str], rotulo: str) -> None:
        """Al escanear el QR de un cajón (A1-S01) o de una ubicación: la grilla
        muestra solo lo que hay ahí, con un botón para volver a ver todo."""
        self._filtro_lugar = (ubicacion_id, sububicacion_id, rotulo)
        self.boton_filtro_lugar.setText(f"📍 {rotulo}   ✕")
        self.boton_filtro_lugar.setVisible(True)
        self._pintar_tabla()

    def quitar_filtro_lugar(self) -> None:
        self._filtro_lugar = None
        self.boton_filtro_lugar.setVisible(False)
        self._pintar_tabla()

    def _pintar_tabla(self) -> None:
        seleccionado = self.item_seleccionado()
        visibles = self.items_visibles()
        self.tabla.setRowCount(len(visibles))
        for fila, i in enumerate(visibles):
            celda_codigo = QTableWidgetItem(qr_icono(i.codigo_qr), i.codigo_qr)
            celda_codigo.setData(Qt.ItemDataRole.UserRole, i.id)
            celda_codigo.setToolTip("Doble clic: ficha y checklists · 🔳 Ver QR: imprimir la etiqueta")
            self.tabla.setItem(fila, COL_CODIGO, celda_codigo)
            celda_nombre = QTableWidgetItem(i.nombre if i.activo else f"{i.nombre}  (BAJA)")
            celda_nombre.setToolTip("\n".join(filter(None, (
                i.observaciones, f"Baja: {i.motivo_baja}" if i.motivo_baja else None,
                f"⚙️ {i.motivo_estado}" if i.motivo_estado else None,
                f"Alta: {formatear_fecha_hora(i.fecha_alta)}" + (f" por {i.creado_por}" if i.creado_por else "")))))
            if not i.activo:
                celda_nombre.setForeground(theme_color("texto_tenue"))
            self.tabla.setItem(fila, COL_NOMBRE, celda_nombre)
            modificacion = formatear_fecha_hora(i.updated_at) + (f" · {i.modificado_por}" if i.modificado_por else "")
            for columna, texto in ((COL_CATEGORIA, i.categoria_legible), (COL_UBICACION, i.ubicacion),
                                   (COL_MARCA, i.marca_modelo or "—"), (COL_SERIE, i.numero_serie or "—"),
                                   (COL_MODIF, modificacion), (COL_CANTIDAD, str(i.cantidad))):
                self.tabla.setItem(fila, columna, QTableWidgetItem(texto))
            self.tabla.setCellWidget(fila, COL_ESTADO, self._celda_estado(i))
        self.tabla.resizeColumnsToContents()
        self.tabla.horizontalHeader().setSectionResizeMode(COL_NOMBRE, QHeaderView.ResizeMode.Stretch)
        ancho = max((self.tabla.cellWidget(f, COL_ESTADO).sizeHint().width()
                     for f in range(self.tabla.rowCount())), default=0)
        self.tabla.setColumnWidth(COL_ESTADO, max(ANCHO_MIN_ESTADO, ancho + 8))

        total = len(self._items)
        self.label_cantidad.setText(f"{len(visibles)} de {total} ítem(s)" if total else "")
        if total:
            self.label_vacio.setText("Ningún ítem coincide con la búsqueda o los filtros.")
        else:
            self.label_vacio.setText("El inventario está vacío." +
                                     (" Cargá el primer activo con \"+ Nuevo ítem\"." if self.puede_editar else ""))
        self.label_vacio.setVisible(not visibles)
        if seleccionado is not None:
            self._seleccionar(seleccionado.id)
        self._actualizar_botones()

    @staticmethod
    def _celda_estado(item: ItemInventario) -> QWidget:
        contenedor = QWidget()
        fila = QHBoxLayout(contenedor)
        fila.setContentsMargins(6, 0, 6, 0)
        if item.activo:
            texto = item.estado_legible.upper()
            chip = _crear_chip(("⚙️ " + texto) if item.fuera_servicio_automatico else texto,
                               TONO_ESTADO.get(item.estado, "neutro"))
            if item.motivo_estado:
                chip.setToolTip(item.motivo_estado)
        else:
            chip = _crear_chip("DADO DE BAJA", "neutro")
        fila.addWidget(chip, 0, Qt.AlignmentFlag.AlignCenter)
        return contenedor

    def _seleccionar(self, item_id: str) -> None:
        for fila in range(self.tabla.rowCount()):
            celda = self.tabla.item(fila, COL_CODIGO)
            if celda is not None and celda.data(Qt.ItemDataRole.UserRole) == item_id:
                self.tabla.selectRow(fila)
                return

    def item_seleccionado(self) -> Optional[ItemInventario]:
        modelo = self.tabla.selectionModel()
        filas = modelo.selectedRows() if modelo else []
        if not filas:
            return None
        celda = self.tabla.item(filas[0].row(), COL_CODIGO)
        item_id = celda.data(Qt.ItemDataRole.UserRole) if celda is not None else None
        return next((i for i in self._items if i.id == item_id), None)

    def _actualizar_botones(self) -> None:
        item = self.item_seleccionado()
        editable = self.puede_editar and item is not None and item.activo
        self.boton_ficha.setEnabled(item is not None and item.activo)
        self.accion_qr.setEnabled(item is not None)
        self.accion_etiquetas.setEnabled(any(i.activo for i in self.items_visibles()))
        self.boton_editar.setEnabled(editable)
        self.boton_baja.setEnabled(editable and not item.es_vehiculo_de_movil)
        self.boton_baja.setToolTip("El vehículo de un móvil se da de baja junto con su ubicación (🗂️ Ubicaciones)."
                                   if item is not None and item.es_vehiculo_de_movil else "")
        self.boton_nuevo.setEnabled(self.puede_editar and not self._sin_credenciales)

    # -- Gestión (solo ADMIN) -------------------------------------------------------

    def _exigir_admin(self) -> bool:
        """Guarda de cada acción (además de los botones ocultos)."""
        if self.puede_editar:
            return True
        QMessageBox.warning(self, "Permiso insuficiente",
                            "Modificar el inventario requiere rol Administrador. Identificate como operador "
                            "desde el chip 👤 de la barra superior.")
        return False

    def _nuevo(self) -> None:
        if not self._exigir_admin():
            return
        if not any(u.activo for u in self._jerarquia.ubicaciones):
            QMessageBox.information(self, "Primero, las ubicaciones",
                                    "Creá al menos una ubicación (ej. Autobomba 1 · A1, o Pañol · DEP) desde "
                                    "\"🗂️ Ubicaciones\": los ítems se numeran según su ubicación.")
            return
        dialogo = DialogoItemInventario(self._jerarquia, None, self)
        if dialogo.exec() == QDialog.DialogCode.Accepted:
            self._guardar(dialogo.datos(), None)

    def _editar(self) -> None:
        item = self.item_seleccionado()
        if item is None or not item.activo or not self.puede_editar:
            return
        dialogo = DialogoItemInventario(self._jerarquia, item, self)
        if dialogo.exec() == QDialog.DialogCode.Accepted:
            self._guardar(dialogo.datos(), item.id)

    def _guardar(self, datos: dict, item_id: Optional[str]) -> None:
        operador, rol = self._operador_id, self._rol
        self.boton_nuevo.setEnabled(False)
        self._ejecutar(
            lambda: self._cliente_factory().guardar(operador, rol, datos, item_id),
            lambda item: self._al_terminar(f"«{item.nombre}» guardado (código {item.codigo_qr}).", item.id),
            lambda msg: self._al_fallar("No se pudo guardar el ítem", msg),
        )

    def _dar_de_baja(self) -> None:
        item = self.item_seleccionado()
        if item is None or not item.activo or not self._exigir_admin():
            return
        motivo, ok = QInputDialog.getText(
            self, "Dar de baja", f"Motivo de la baja de «{item.nombre}» ({item.codigo_qr}):\n"
            "(queda en el historial; el ítem deja de figurar en el inventario activo)")
        if not ok or not motivo.strip():
            return
        operador, rol = self._operador_id, self._rol
        self._ejecutar(
            lambda: self._cliente_factory().dar_de_baja(operador, rol, item.id, motivo),
            lambda _r: self._al_terminar(f"«{item.nombre}» dado de baja.", None),
            lambda msg: self._al_fallar("No se pudo dar de baja", msg),
        )

    # -- Jerarquía, auditoría y controles -------------------------------------------

    def _abrir_ubicaciones(self) -> None:
        from app.ui.inventario_jerarquia import DialogoUbicaciones

        dialogo = DialogoUbicaciones(self._jerarquia, self._operador_id, self._rol, self.puede_editar,
                                     self._cliente_factory, self)
        dialogo.exec()
        if dialogo.cambio:
            self.refrescar()

    def _abrir_auditoria(self) -> None:
        from app.ui.inventario_jerarquia import DialogoAuditoria

        item = self.item_seleccionado()
        registro = item.id if item else None
        titulo = f"Historial de {item.codigo_qr} · {item.nombre}" if item else "Historial del inventario"
        self._ejecutar(lambda: self._cliente_factory().auditoria(registro),
                       lambda eventos: DialogoAuditoria(eventos, titulo, self).exec(),
                       lambda msg: self._al_fallar("No se pudo leer el historial", msg))

    def _abrir_controles(self) -> None:
        from app.ui.inventario_jerarquia import DialogoControles

        def cargar():
            c = self._cliente_factory()
            return c.estado_controles(), c.novedades(), c.controles()

        self._ejecutar(cargar, lambda d: DialogoControles(*d, cliente_factory=self._cliente_factory, parent=self).exec(),
                       lambda msg: self._al_fallar("No se pudieron leer los controles", msg))

    # -- QR -------------------------------------------------------------------------

    def _pedir_ficha(self) -> None:
        item = self.item_seleccionado()
        if item is not None and item.activo:
            self.ficha_solicitada.emit(item.codigo_qr)

    def _ver_qr(self) -> None:
        item = self.item_seleccionado()
        if item is not None:
            DialogoQrActivo(item.codigo_qr, item.nombre, item.ubicacion, self).exec()

    def _exportar_etiquetas(self) -> None:
        exportar_etiquetas(self, activos_para_etiquetas(i for i in self.items_visibles() if i.activo))

    def _abrir_generador_qr(self) -> None:
        from app.ui.qr_generador import abrir_generador_qr

        abrir_generador_qr(self, self._jerarquia)

    # -- Excel masivo (SOLO ADMIN) ----------------------------------------------------

    def _descargar_plantilla_excel(self) -> None:
        from app.services.inventario_importador import NOMBRE_PLANTILLA
        from app.services.inventario_service import InventarioError, guardar_plantilla_importacion

        if not self._exigir_admin():
            return
        ruta, _ = QFileDialog.getSaveFileName(self, "Guardar plantilla de inventario", NOMBRE_PLANTILLA,
                                              "Planilla de Excel (*.xlsx)")
        if not ruta:
            return
        ubicaciones = [(u.codigo, u.nombre, u.tipo_legible) for u in self._jerarquia.ubicaciones if u.activo]
        try:
            guardar_plantilla_importacion(ruta, self._operador_id, self._rol, ubicaciones)
        except (InventarioError, OSError) as e:
            QMessageBox.warning(self, "No se pudo guardar la plantilla", str(e))
            return
        QMessageBox.information(self, "Plantilla guardada",
                                f"Se guardó {ruta}.\n\nCompletá la hoja «inventario» (una fila por ítem) y "
                                "cargala con «📊 Excel ▾ → Importar desde Excel».")

    def _importar_excel(self) -> None:
        """Mismo flujo que el de 🗂️ Ubicaciones: validación en la PC, resumen y todo o nada."""
        from app.ui.inventario_jerarquia import DialogoUbicaciones

        if not self._exigir_admin():
            return
        ruta, _ = QFileDialog.getOpenFileName(self, "Importar inventario desde Excel", "",
                                              "Planilla de Excel (*.xlsx *.xlsm)")
        if not ruta:
            return
        # La importación corre dentro del árbol de ubicaciones: al terminar se ve el resultado.
        dialogo = DialogoUbicaciones(self._jerarquia, self._operador_id, self._rol, True,
                                     self._cliente_factory, self)
        QTimer.singleShot(0, lambda: dialogo.importar_archivo(ruta))
        dialogo.exec()
        if dialogo.cambio:
            self.refrescar()

    def _al_terminar(self, texto: str, seleccionar: Optional[str]) -> None:
        self._aviso_pendiente = texto[:70]
        self._seleccionar_tras_carga = seleccionar
        self._actualizar_botones()
        self.refrescar()

    def _al_fallar(self, titulo: str, mensaje: str) -> None:
        self._actualizar_botones()
        QMessageBox.warning(self, titulo, mensaje)


def _boton_menu(texto: str, parent: QWidget) -> tuple:
    """Botón con menú desplegable (subsección de acciones secundarias)."""
    boton = QPushButton(texto, parent)
    boton.setObjectName("botonLimpiar")
    menu = QMenu(boton)
    boton.setMenu(menu)
    return boton, menu


def _clave_ubicacion(item: ItemInventario) -> Optional[str]:
    return item.ubicacion_id or item.ubicacion or None


def theme_color(token: str):
    from PySide6.QtGui import QColor

    return QColor(theme.color(token))

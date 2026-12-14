"""
Generador de QR del cuartel: etiquetas para unidades (A1, M250…), cajones /
bolsos (sub-ubicaciones), ítems correlativos y cilindros ERA.

  * Lista con casillas, filtro por tipo y buscador (código, nombre o
    ubicación / N° de serie). "Marcar visibles" tilda lo filtrado.
  * Vista previa de la etiqueta tal como se imprime (QR + código + texto
    legible), del elemento resaltado.
  * Salidas: PDF A4 (grilla 3 x 7), impresora del sistema o una imagen PNG por
    etiqueta (para pegar en otro documento o mandar a imprimir afuera).

Se abre desde Inventario ("🏷️ QR ▾ → Generador de QR"), Mantenimiento y los
Cilindros ERA. Lee la jerarquía y los cilindros de la nube en segundo plano
(los que ya tenga la página se reusan). Ver app/services/qr_service.py.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from PySide6.QtCore import QUrl, Qt
from PySide6.QtGui import QDesktopServices, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.services import qr_service
from app.services.qr_service import TIPOS_QR, ElementoQr
from app.ui.mantenimiento_view import _ConTareas
from app.ui.qr_etiquetas import _carpeta_salida, exportar_etiquetas, imprimir_etiquetas

TODOS = "__todos__"
ANCHO_PREVIA = 360


def _cargar_desde_nube(jerarquia: Any = None) -> Dict[str, Any]:
    """Jerarquía (si no vino) + cilindros ERA. Sin ERA el generador sirve igual."""
    from app.services.era_service import EraCliente
    from app.services.inventario_service import InventarioCliente

    if jerarquia is None:
        jerarquia = InventarioCliente().jerarquia()
    try:
        cilindros = EraCliente().cilindros()
    except Exception:  # noqa: BLE001 - sin módulo ERA en la base: se rotula el resto
        cilindros = []
    return {"jerarquia": jerarquia, "cilindros": cilindros}


class DialogoGeneradorQr(QDialog, _ConTareas):
    def __init__(self, elementos: Optional[Sequence[ElementoQr]] = None, parent: Optional[QWidget] = None,
                 tipo_inicial: str = TODOS,
                 cargar: Optional[Callable[[], Dict[str, Any]]] = None) -> None:
        """`elementos`: catálogo ya armado (tests); si es None se llama a `cargar`
        en segundo plano (por defecto, la nube)."""
        super().__init__(parent)
        self._init_tareas()
        self._elementos: List[ElementoQr] = list(elementos or [])
        self._marcados: set = set()
        self.setWindowTitle("Generador de códigos QR")
        self.resize(940, 600)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(10)
        titulo = QLabel("Generador de códigos QR", self)
        titulo.setObjectName("tituloSeccion")
        layout.addWidget(titulo)
        ayuda = QLabel("Tildá uno o varios elementos y exportalos en hoja A4 (PDF), a la impresora o como "
                       "imágenes PNG. Cada cajón lleva su QR propio (A1-S01): al escanearlo se abre ese cajón.", self)
        ayuda.setObjectName("ayudaSeccion")
        ayuda.setWordWrap(True)
        layout.addWidget(ayuda)

        filtros = QHBoxLayout()
        self.combo_tipo = QComboBox(self)
        self.combo_tipo.addItem("Todos los tipos", TODOS)
        for codigo, texto in TIPOS_QR.items():
            self.combo_tipo.addItem(texto, codigo)
        self.campo_buscar = QLineEdit(self)
        self.campo_buscar.setPlaceholderText("🔎 Código, nombre, ubicación o N° de serie…")
        self.campo_buscar.setClearButtonEnabled(True)
        self.boton_marcar = QPushButton("☑ Marcar visibles", self)
        self.boton_desmarcar = QPushButton("☐ Ninguno", self)
        for b in (self.boton_marcar, self.boton_desmarcar):
            b.setObjectName("botonHerramienta")
        filtros.addWidget(self.combo_tipo)
        filtros.addWidget(self.campo_buscar, 1)
        filtros.addWidget(self.boton_marcar)
        filtros.addWidget(self.boton_desmarcar)
        layout.addLayout(filtros)

        cuerpo = QHBoxLayout()
        self.lista = QListWidget(self)
        self.lista.setAlternatingRowColors(True)
        cuerpo.addWidget(self.lista, 1)
        lateral = QVBoxLayout()
        self.previa = QLabel("Elegí un elemento para ver la etiqueta.", self)
        self.previa.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.previa.setFixedWidth(ANCHO_PREVIA)
        self.previa.setMinimumHeight(int(ANCHO_PREVIA * qr_service.ALTO_ETIQUETA_PX / qr_service.ANCHO_ETIQUETA_PX))
        self.previa.setWordWrap(True)
        self.previa.setStyleSheet("background: white; color: #444; border-radius: 6px; padding: 6px;")
        lateral.addWidget(self.previa)
        self.label_cantidad = QLabel("", self)
        self.label_cantidad.setObjectName("ayudaSeccion")
        lateral.addWidget(self.label_cantidad)
        lateral.addStretch(1)
        cuerpo.addLayout(lateral)
        layout.addLayout(cuerpo, 1)

        acciones = QHBoxLayout()
        self.boton_pdf = QPushButton("📄 PDF A4", self)
        self.boton_pdf.setObjectName("botonPrimarioRojo")
        self.boton_pdf.setToolTip("Hoja A4 con 21 etiquetas por página, lista para imprimir y recortar")
        self.boton_imprimir = QPushButton("🖨️ Imprimir", self)
        self.boton_imprimir.setObjectName("botonPrimarioAzul")
        self.boton_png = QPushButton("🖼️ Imágenes PNG", self)
        self.boton_png.setObjectName("botonLimpiar")
        self.boton_png.setToolTip("Una imagen por etiqueta (70 x 42 mm a 300 dpi) en la carpeta que elijas")
        for b in (self.boton_pdf, self.boton_imprimir, self.boton_png):
            acciones.addWidget(b)
        acciones.addStretch(1)
        cerrar = QPushButton("Cerrar", self)
        cerrar.clicked.connect(self.accept)
        acciones.addWidget(cerrar)
        layout.addLayout(acciones)

        self.combo_tipo.currentIndexChanged.connect(self._pintar)
        self.campo_buscar.textChanged.connect(self._pintar)
        self.boton_marcar.clicked.connect(self.marcar_visibles)
        self.boton_desmarcar.clicked.connect(self.desmarcar_todo)
        self.lista.itemChanged.connect(self._al_tildar)
        self.lista.currentItemChanged.connect(lambda *_: self._actualizar_previa())
        self.boton_pdf.clicked.connect(self.exportar_pdf)
        self.boton_imprimir.clicked.connect(self.imprimir)
        self.boton_png.clicked.connect(self.exportar_png)

        indice = self.combo_tipo.findData(tipo_inicial)
        self.combo_tipo.setCurrentIndex(max(0, indice))
        if elementos is None:
            self.lista.setEnabled(False)
            self.label_cantidad.setText("Cargando unidades, ítems y cilindros…")
            self._ejecutar(cargar or _cargar_desde_nube, self._al_cargar, self._al_fallar_carga)
        self._pintar()

    # -- Datos ------------------------------------------------------------------------

    def _al_cargar(self, datos: Dict[str, Any]) -> None:
        j = datos["jerarquia"]
        self.set_elementos(qr_service.elementos_qr(j.ubicaciones, j.sububicaciones, j.items, datos["cilindros"]))

    def _al_fallar_carga(self, mensaje: str) -> None:
        self.lista.setEnabled(True)
        self.label_cantidad.setText(f"No se pudo leer el inventario: {mensaje}")

    def set_elementos(self, elementos: Sequence[ElementoQr]) -> None:
        self._elementos = list(elementos)
        self._marcados &= {e.clave for e in self._elementos}
        self.lista.setEnabled(True)
        self._pintar()

    def visibles(self) -> List[ElementoQr]:
        tipo, texto = self.combo_tipo.currentData(), self.campo_buscar.text()
        return [e for e in self._elementos if (tipo == TODOS or e.tipo == tipo) and e.coincide(texto)]

    def seleccionados(self) -> List[ElementoQr]:
        """Los tildados, en el orden del catálogo (aunque el filtro los oculte)."""
        return [e for e in self._elementos if e.clave in self._marcados]

    # -- Lista ------------------------------------------------------------------------

    def _pintar(self) -> None:
        actual = self.lista.currentItem()
        clave_actual = actual.data(Qt.ItemDataRole.UserRole) if actual else None
        self.lista.blockSignals(True)
        self.lista.clear()
        for e in self.visibles():
            icono = TIPOS_QR.get(e.tipo, "").split(" ")[0]
            detalle = f"  —  {e.detalle}" if e.detalle else ""
            item = QListWidgetItem(f"{icono} {e.codigo} · {e.titulo}{detalle}")
            item.setData(Qt.ItemDataRole.UserRole, e.clave)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if e.clave in self._marcados else Qt.CheckState.Unchecked)
            self.lista.addItem(item)
            if e.clave == clave_actual:
                self.lista.setCurrentItem(item)
        self.lista.blockSignals(False)
        if self.lista.currentItem() is None and self.lista.count():
            self.lista.setCurrentRow(0)
        self._actualizar_previa()
        self._actualizar_cantidad()

    def _al_tildar(self, item: QListWidgetItem) -> None:
        clave = item.data(Qt.ItemDataRole.UserRole)
        if item.checkState() == Qt.CheckState.Checked:
            self._marcados.add(clave)
        else:
            self._marcados.discard(clave)
        self._actualizar_cantidad()

    def marcar_visibles(self) -> None:
        self._marcados |= {e.clave for e in self.visibles()}
        self._pintar()

    def desmarcar_todo(self) -> None:
        self._marcados.clear()
        self._pintar()

    def _actualizar_cantidad(self) -> None:
        n = len(self._marcados)
        if self.lista.isEnabled():
            hojas = -(-n // (qr_service.ETIQUETAS_POR_FILA * qr_service.FILAS_POR_PAGINA)) if n else 0
            self.label_cantidad.setText(f"{n} seleccionado(s) · {hojas} hoja(s) A4" if n else
                                        f"{len(self.visibles())} elemento(s). Tildá los que quieras rotular.")
        for b in (self.boton_pdf, self.boton_imprimir, self.boton_png):
            b.setEnabled(n > 0)

    def _elemento_actual(self) -> Optional[ElementoQr]:
        item = self.lista.currentItem()
        clave = item.data(Qt.ItemDataRole.UserRole) if item else None
        return next((e for e in self._elementos if e.clave == clave), None)

    def _actualizar_previa(self) -> None:
        e = self._elemento_actual()
        if e is None:
            self.previa.setPixmap(QPixmap())
            self.previa.setText("Elegí un elemento para ver la etiqueta.")
            return
        imagen = qr_service.etiqueta_qimage(e.codigo, e.titulo, e.detalle, qr_service.url_base_movil())
        self.previa.setPixmap(QPixmap.fromImage(imagen).scaledToWidth(
            ANCHO_PREVIA - 12, Qt.TransformationMode.SmoothTransformation))

    # -- Salidas ------------------------------------------------------------------------

    def _etiquetas(self) -> List[tuple]:
        return [e.como_etiqueta() for e in self.seleccionados()]

    def exportar_pdf(self) -> None:
        exportar_etiquetas(self, self._etiquetas(), nombre="Etiquetas_QR_Cuartel")

    def imprimir(self) -> None:
        if self._etiquetas():
            imprimir_etiquetas(self, self._etiquetas())

    def exportar_png(self, carpeta: Optional[str] = None) -> List[Path]:
        etiquetas = self._etiquetas()
        if not etiquetas:
            return []
        if carpeta is None:
            carpeta = QFileDialog.getExistingDirectory(self, "Carpeta para las imágenes QR", str(_carpeta_salida()))
            if not carpeta:
                return []
        try:
            rutas = qr_service.exportar_etiquetas_png(etiquetas, Path(carpeta))
        except (OSError, ValueError) as e:
            QMessageBox.warning(self, "No se pudieron exportar las imágenes", str(e))
            return []
        respuesta = QMessageBox.question(
            self, "Imágenes exportadas", f"{len(rutas)} imagen(es) PNG en:\n{carpeta}\n\n¿Abrir la carpeta?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes)
        if respuesta == QMessageBox.StandardButton.Yes:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(carpeta)))
        return rutas


def abrir_generador_qr(parent: Optional[QWidget], jerarquia: Any = None, tipo_inicial: str = TODOS) -> None:
    """Punto de entrada común (Inventario / Mantenimiento / ERA). Reusa la
    jerarquía que ya tiene la página, si hay; si está vacía la lee de la nube."""
    if jerarquia is not None and not getattr(jerarquia, "ubicaciones", None):
        jerarquia = None
    DialogoGeneradorQr(None, parent, tipo_inicial,
                       cargar=lambda: _cargar_desde_nube(jerarquia)).exec()

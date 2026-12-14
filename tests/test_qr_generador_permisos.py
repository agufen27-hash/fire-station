"""Generador de QR (unidades, cajones, ítems, ERA) y permisos de Administrador
en los importadores masivos (Excel de inventario y CSV de tareas)."""

from types import SimpleNamespace
from unittest import mock

import pytest
from openpyxl import load_workbook
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QMessageBox

from app.services import qr_service
from app.services.inventario_importador import (
    EJEMPLOS_PLANTILLA,
    ENCABEZADOS_PLANTILLA,
    HOJA,
    PlanillaInvalida,
    leer_planilla,
)
from app.services.inventario_service import (
    InventarioError,
    Jerarquia,
    Sububicacion,
    Ubicacion,
    guardar_plantilla_importacion,
    item_desde_fila,
)

pytestmark = pytest.mark.rapido


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def sin_url_movil(monkeypatch):
    monkeypatch.setattr(qr_service, "url_base_movil", lambda: None)


def _ubicacion(uid, codigo, nombre, activo=True, orden=10):
    return Ubicacion(id=uid, codigo=codigo, nombre=nombre, tipo="MOVIL", frecuencia_control="SEMANAL",
                     orden=orden, activo=activo)


def _item(iid, codigo, nombre, ubicacion="A1 · Autobomba 1", activo=True):
    return item_desde_fila({"id": iid, "codigo_qr": codigo, "nombre": nombre, "categoria": "HERRAMIENTA",
                            "ubicacion": ubicacion, "estado": "OPERATIVO", "activo": activo})


def _cilindro(codigo, serie, activo=True):
    return SimpleNamespace(codigo_qr=codigo, numero_serie=serie, nombre="Cilindro 6,8 L", ubicacion="DEP · Depósito",
                           activo=activo)


def _jerarquia():
    ubicaciones = [_ubicacion("u1", "A1", "Autobomba 1"), _ubicacion("u2", "M250", "MAN TGM-250", orden=20),
                   _ubicacion("u9", "VIEJA", "Dada de baja", activo=False)]
    subs = [Sububicacion("s1", "u1", "Cajón N° 5", 10, True), Sububicacion("s2", "u2", "Cabina", 10, True),
            Sububicacion("s3", "u9", "Cajón huérfano", 10, True), Sububicacion("s4", "u1", "Baja", 20, False)]
    items = [_item("i1", "A1-01", "Hacha"), _item("i2", "A1-02", "Baja", activo=False),
             _item("i3", "ERA-001", "Cilindro 6,8 L")]
    return Jerarquia(ubicaciones, subs, items)


def _catalogo():
    j = _jerarquia()
    return qr_service.elementos_qr(j.ubicaciones, j.sububicaciones, j.items,
                                   [_cilindro("ERA-001", "SN-778"), _cilindro("ERA-099", "X", activo=False)])


# -- Catálogo del generador ------------------------------------------------------------

def test_catalogo_cubre_unidades_cajones_items_y_era():
    elementos = _catalogo()
    resumen = [(e.tipo, e.codigo, e.titulo) for e in elementos]
    assert resumen == [
        ("UNIDAD", "A1", "Autobomba 1"),
        ("UNIDAD", "M250", "MAN TGM-250"),
        ("SUBUBICACION", "A1", "Cajón N° 5"),        # sin código propio en el fixture: cae al de su unidad
        ("SUBUBICACION", "M250", "Cabina"),
        ("ITEM", "A1-01", "Hacha"),                  # el ERA no se duplica como ítem
        ("ERA", "ERA-001", "Cilindro 6,8 L · N° serie SN-778"),
    ]
    cajon = elementos[2]
    assert cajon.detalle == "A1 · Autobomba 1" and cajon.como_etiqueta() == ("A1", "Cajón N° 5", "A1 · Autobomba 1")
    assert len({e.clave for e in elementos}) == len(elementos)
    assert elementos[5].coincide("sn-778") and not elementos[4].coincide("sn-778")


def test_png_por_etiqueta_con_qr_legible(app, tmp_path):
    etiquetas = [e.como_etiqueta() for e in _catalogo()]
    rutas = qr_service.exportar_etiquetas_png(etiquetas, tmp_path)
    assert len(rutas) == len(etiquetas) == len(set(rutas))         # dos "A1" no se pisan
    imagen = QImage(str(rutas[-1]))
    assert (imagen.width(), imagen.height()) == (qr_service.ANCHO_ETIQUETA_PX, qr_service.ALTO_ETIQUETA_PX)
    if qr_service.decodificador_disponible():
        assert "ERA-001" in qr_service.decodificar_qimage(imagen)
    with pytest.raises(ValueError):
        qr_service.exportar_etiquetas_png([], tmp_path)


def test_pdf_a4_de_varias_hojas(app, tmp_path):
    etiquetas = [(f"A1-{n:02d}", f"Ítem {n}", "A1") for n in range(1, 23)]
    ruta, paginas = qr_service.exportar_etiquetas_pdf(etiquetas, tmp_path / "e.pdf")
    assert paginas == 2 and ruta.read_bytes().startswith(b"%PDF")


def test_dialogo_generador_filtra_selecciona_y_exporta(app, tmp_path):
    from app.ui.qr_generador import DialogoGeneradorQr

    d = DialogoGeneradorQr(_catalogo())
    assert d.lista.count() == 6 and not d.boton_pdf.isEnabled()
    d.combo_tipo.setCurrentIndex(d.combo_tipo.findData(qr_service.TIPO_SUBUBICACION))
    assert [e.titulo for e in d.visibles()] == ["Cajón N° 5", "Cabina"]
    d.marcar_visibles()
    d.combo_tipo.setCurrentIndex(0)
    d.campo_buscar.setText("era")
    d.lista.item(0).setCheckState(Qt.CheckState.Checked)
    assert [e.codigo for e in d.seleccionados()] == ["A1", "M250", "ERA-001"]
    assert d.boton_pdf.isEnabled() and "3 seleccionado(s)" in d.label_cantidad.text()
    assert not d.previa.pixmap().isNull()
    with mock.patch("app.ui.qr_generador.QMessageBox.question", return_value=QMessageBox.StandardButton.No):
        rutas = d.exportar_png(str(tmp_path))
    assert len(rutas) == 3
    d.desmarcar_todo()
    assert d.seleccionados() == [] and not d.boton_png.isEnabled()


def test_dialogo_generador_carga_en_segundo_plano(app):
    from app.ui.qr_generador import DialogoGeneradorQr

    j = _jerarquia()
    with mock.patch.object(DialogoGeneradorQr, "_ejecutar", lambda self, f, ok, err: ok(f())):
        d = DialogoGeneradorQr(None, tipo_inicial=qr_service.TIPO_UNIDAD,
                               cargar=lambda: {"jerarquia": j, "cilindros": []})
    assert [e.codigo for e in d.visibles()] == ["A1", "M250"] and d.lista.isEnabled()


# -- Excel de inventario: SOLO ADMIN ---------------------------------------------------

@pytest.mark.parametrize("operador, rol", [(None, "ADMIN"), (4, "BOMBERO"), (4, "JEFATURA"), (4, "ESTADISTICA")])
def test_plantilla_excel_rechaza_no_admin(tmp_path, operador, rol):
    ruta = tmp_path / "plantilla.xlsx"
    with pytest.raises(InventarioError):
        guardar_plantilla_importacion(ruta, operador, rol)
    assert not ruta.exists()


def test_plantilla_excel_admin_es_importable(tmp_path):
    ruta = guardar_plantilla_importacion(tmp_path / "plantilla_inventario_fire_station.xlsx", 4, "ADMIN",
                                         [("A1", "Autobomba 1", "Móvil")])
    libro = load_workbook(ruta)
    hoja = libro[HOJA]
    assert tuple(c.value for c in hoja[1][:6]) == ENCABEZADOS_PLANTILLA
    assert libro["ubicaciones"]["B2"].value == "Autobomba 1"
    with pytest.raises(PlanillaInvalida, match="no tiene filas"):     # vacía: no importa nada
        leer_planilla(ruta)
    for fila in EJEMPLOS_PLANTILLA:                                    # con los ejemplos: válida
        hoja.append(list(fila))
    libro.save(ruta)
    assert len(leer_planilla(ruta).filas) == len(EJEMPLOS_PLANTILLA)


class _InvFalso:
    def listar(self, incluir_bajas=False):
        return []


def _pagina_inventario():
    from app.ui.inventario_view import PaginaInventario

    pagina = PaginaInventario(cliente_factory=_InvFalso)
    pagina._al_cargar([])
    return pagina


def test_inventario_excel_oculto_y_bloqueado_para_no_admin(app):
    pagina = _pagina_inventario()
    for operador, rol in ((None, None), (4, "BOMBERO"), (4, "JEFATURA"), (None, "ADMIN")):
        pagina.set_operador(operador, rol)
        assert pagina.boton_menu_excel.isHidden()
        assert not pagina.accion_plantilla_excel.isEnabled() and not pagina.accion_importar_excel.isEnabled()
        with mock.patch("app.ui.inventario_view.QMessageBox.warning") as aviso, \
                mock.patch("app.ui.inventario_view.QFileDialog.getSaveFileName") as guardar, \
                mock.patch("app.ui.inventario_view.QFileDialog.getOpenFileName") as abrir:
            pagina._descargar_plantilla_excel()
            pagina._importar_excel()
        assert aviso.call_count == 2
        guardar.assert_not_called()
        abrir.assert_not_called()


def test_inventario_admin_descarga_plantilla(app, tmp_path):
    pagina = _pagina_inventario()
    pagina.set_operador(4, "ADMIN")
    assert not pagina.boton_menu_excel.isHidden() and pagina.accion_importar_excel.isEnabled()
    destino = tmp_path / "plantilla_inventario_fire_station.xlsx"
    with mock.patch("app.ui.inventario_view.QFileDialog.getSaveFileName", return_value=(str(destino), "")), \
            mock.patch("app.ui.inventario_view.QMessageBox.information"):
        pagina._descargar_plantilla_excel()
    assert destino.exists()


def test_inventario_barra_agrupada_sin_textos_cortados(app):
    pagina = _pagina_inventario()
    pagina.set_operador(4, "ADMIN")
    pagina.resize(1366 - 230, 700)           # 1366 px menos la barra lateral
    pagina.show()
    QApplication.processEvents()
    try:
        from PySide6.QtWidgets import QPushButton

        for boton in pagina.findChildren(QPushButton):
            if boton.isVisible() and boton.text():
                assert boton.width() >= boton.sizeHint().width(), boton.text()
        menus = [a.text() for a in pagina.boton_menu_qr.menu().actions() if a.text()]
        assert any("Generador" in t for t in menus)
    finally:
        pagina.hide()


# -- CSV de tareas de mantenimiento: SOLO ADMIN ------------------------------------------

class _MantFalso:
    def items(self):
        return []


def _pagina_mantenimiento():
    from app.ui.mantenimiento_view import PaginaMantenimiento

    pagina = PaginaMantenimiento(cliente_factory=_MantFalso)
    pagina._al_cargar([])
    return pagina


def test_mantenimiento_importar_csv_solo_admin(app):
    pagina = _pagina_mantenimiento()
    pagina.set_operador(4, "BOMBERO", "Pérez")
    assert not pagina.accion_importar_csv.isVisible() and not pagina.accion_semaforos.isVisible()
    assert pagina.accion_plantilla_csv.isVisible()                    # la plantilla la baja cualquiera
    with mock.patch("app.ui.mantenimiento_view.QMessageBox.warning") as aviso, \
            mock.patch("app.ui.mantenimiento_view.DialogoPlantillas") as dialogo:
        pagina.importar_csv()
    aviso.assert_called_once()
    dialogo.assert_not_called()

    pagina.set_operador(4, "ADMIN", "Pérez")
    assert pagina.accion_importar_csv.isVisible()
    with mock.patch("app.ui.mantenimiento_view.DialogoPlantillas") as dialogo:
        pagina.importar_csv()
    dialogo.assert_called_once()


def test_plantilla_csv_sin_nube_tiene_12_columnas_y_ejemplos():
    import csv
    import io

    from app.services import mantenimiento_csv as mc

    datos = mc.generar_plantilla([])
    assert datos.startswith(b"\xef\xbb\xbf")                          # UTF-8 con BOM
    filas = list(csv.reader(io.StringIO(datos.decode("utf-8-sig")), delimiter=mc.SEPARADOR_PLANTILLA))
    assert tuple(filas[0]) == mc.COLUMNAS and len(mc.COLUMNAS) == 12
    assert any(f[0].startswith("#EJ-") for f in filas[1:])
    assert all(len(f) == 12 for f in filas)

"""UI de escritorio: jerarquía de inventario, recargas ERA, preventivos y semáforos."""

from unittest import mock

import pytest
from PySide6.QtWidgets import QApplication

from app.services import era_service as es
from app.services import mantenimiento_service as ms
from app.services.inventario_service import (
    Jerarquia,
    item_desde_fila,
    sububicacion_desde_fila,
    ubicacion_desde_fila,
)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _jerarquia():
    ubicaciones = [
        ubicacion_desde_fila({"id": "u1", "codigo": "A1", "nombre": "Autobomba 1", "tipo": "MOVIL", "orden": 1,
                              "activo": True, "ultimo_correlativo": 22, "vehiculo_item_id": "v1"}),
        ubicacion_desde_fila({"id": "u2", "codigo": "DEP", "nombre": "Pañol", "tipo": "DEPOSITO", "orden": 2,
                              "activo": True, "ultimo_correlativo": 3}),
    ]
    subs = [sububicacion_desde_fila({"id": "s1", "ubicacion_id": "u1", "nombre": "Cajón N° 5", "orden": 5,
                                     "activo": True})]
    base = {"categoria": "HERRAMIENTA", "estado": "OPERATIVO", "activo": True,
            "fecha_alta": "2026-12-01T10:00:00+00:00", "updated_at": "2026-12-01T10:00:00+00:00"}
    items = [
        item_desde_fila({**base, "id": "v1", "codigo_qr": "A1", "nombre": "Autobomba 1", "categoria": "VEHICULO",
                         "ubicacion": "Autobomba 1", "ubicacion_id": "u1", "numero_correlativo": 0}),
        item_desde_fila({**base, "id": "i7", "codigo_qr": "A1-07", "nombre": "Tijera hidráulica",
                         "ubicacion": "Autobomba 1 › Cajón N° 5", "ubicacion_id": "u1", "sububicacion_id": "s1",
                         "numero_correlativo": 7}),
        item_desde_fila({**base, "id": "d1", "codigo_qr": "DEP-01", "nombre": "Motosierra", "ubicacion": "Pañol",
                         "ubicacion_id": "u2", "numero_correlativo": 1, "cantidad": 2}),
    ]
    return Jerarquia(ubicaciones, subs, items)


# -- Inventario -----------------------------------------------------------------------

def test_dialogo_item_alta_usa_correlativo_y_sub_ubicacion(app):
    from app.ui.inventario_view import DialogoItemInventario

    d = DialogoItemInventario(_jerarquia())
    assert d.campo_codigo.placeholderText() == "Automático: A1-23"
    d.combo_sub.setCurrentIndex(d.combo_sub.findData("s1"))
    d.campo_nombre.setText("Bolso de trauma")
    d.campo_cantidad.setValue(2)
    datos = d.datos()
    assert "codigo_qr" not in datos
    assert datos["ubicacion_id"] == "u1" and datos["sububicacion_id"] == "s1" and datos["cantidad"] == 2
    d.combo_ubicacion.setCurrentIndex(d.combo_ubicacion.findData("u2"))
    assert d.combo_sub.count() == 1 and d.campo_codigo.placeholderText() == "Automático: DEP-04"


def test_dialogo_item_mover_ofrece_conservar_codigo_y_vehiculo_no_se_mueve(app):
    from app.ui.inventario_view import DialogoItemInventario

    j = _jerarquia()
    d = DialogoItemInventario(j, j.items[1])
    assert d.campo_codigo.isReadOnly() and d.check_conservar.isHidden()
    d.combo_ubicacion.setCurrentIndex(d.combo_ubicacion.findData("u2"))
    assert not d.check_conservar.isHidden() and "DEP-04" in d.label_ayuda.text()
    d.check_conservar.setChecked(True)
    assert d.datos()["conservar_codigo"] is True
    vehiculo = DialogoItemInventario(j, j.items[0])
    assert not vehiculo.combo_ubicacion.isEnabled() and not vehiculo.combo_categoria.isEnabled()


class _ClienteInv:
    def jerarquia(self, incluir_bajas=False):
        return _jerarquia()


def test_pagina_inventario_filtra_por_ubicacion_y_protege_el_vehiculo(app):
    from app.ui.inventario_view import PaginaInventario

    pagina = PaginaInventario(cliente_factory=_ClienteInv)
    pagina._al_cargar(_jerarquia())
    pagina.set_operador(1, "ADMIN")
    pagina.combo_ubicacion.setCurrentIndex(pagina.combo_ubicacion.findData("u1"))
    assert sorted(i.codigo_qr for i in pagina.items_visibles()) == ["A1", "A1-07"]
    fila_vehiculo = next(f for f in range(pagina.tabla.rowCount()) if pagina.tabla.item(f, 0).text() == "A1")
    pagina.tabla.selectRow(fila_vehiculo)
    assert pagina.boton_editar.isEnabled() and not pagina.boton_baja.isEnabled()
    assert "Ubicaciones" in pagina.boton_baja.toolTip()


def test_alta_sin_ubicaciones_pide_crearlas(app):
    from app.ui.inventario_view import PaginaInventario

    pagina = PaginaInventario(cliente_factory=_ClienteInv)
    pagina._al_cargar([])
    pagina.set_operador(1, "ADMIN")
    with mock.patch("app.ui.inventario_view.QMessageBox.information") as aviso:
        pagina._nuevo()
    assert "Ubicaciones" in aviso.call_args.args[2]


def test_arbol_de_ubicaciones_solo_admin_edita(app):
    from app.ui.inventario_jerarquia import DialogoUbicaciones

    consulta = DialogoUbicaciones(_jerarquia(), 4, "BOMBERO", admin=False)
    assert consulta.arbol.topLevelItemCount() == 2 and consulta.arbol.topLevelItem(0).childCount() == 1
    assert consulta.boton_ubicacion.isHidden() and consulta.boton_baja.isHidden()
    admin = DialogoUbicaciones(_jerarquia(), 4, "ADMIN", admin=True)
    assert not admin.boton_ubicacion.isHidden() and not admin.boton_sub.isEnabled()
    admin.arbol.setCurrentItem(admin.arbol.topLevelItem(0).child(0))
    assert admin.seleccion() == ("S", "s1") and admin._ubicacion_de_seleccion().codigo == "A1"


def test_dialogo_ubicacion_movil_pide_datos_del_vehiculo(app):
    from app.ui.inventario_jerarquia import DialogoUbicacion

    d = DialogoUbicacion()
    d.campo_codigo.setText("a2")
    d.campo_nombre.setText("Autobomba 2")
    d.combo_tipo.setCurrentIndex(d.combo_tipo.findData("MOVIL"))
    d.campo_serie.setText("AB123CD")
    datos = d.datos()
    assert datos["codigo"] == "A2" and datos["vehiculo"]["numero_serie"] == "AB123CD"
    assert "A2-01" in d.label_ayuda.text()
    d.campo_codigo.setText("2A")
    assert not d.botones.button(d.botones.StandardButton.Ok).isEnabled()


# -- ERA -------------------------------------------------------------------------------

def _cilindro(**kw):
    base = {"item_id": "c1", "codigo_qr": "A1-08", "nombre": "Cilindro ERA SN1", "numero_serie": "SN1",
            "estado": "OPERATIVO", "activo": True, "presion_nominal": 2216, "unidad_presion": "PSI",
            "estado_prueba": "VIGENTE", "vida_util_vencida": False}
    base.update(kw)
    return es.cilindro_desde_fila(base)


def test_dialogo_recarga_prevision_en_vivo(app):
    from app.ui.era_view import DialogoRecargaEra

    d = DialogoRecargaEra(_cilindro(), "Agustín", lambda *a: None)
    d.campo_inicial.setValue(300)
    d.campo_final.setValue(2216)
    assert d.boton_firmar.isEnabled() and "COMPLETA" in d.label_prevision.text()
    d.campo_final.setValue(1800)
    assert d.boton_firmar.isEnabled() and "PARCIAL" in d.label_prevision.text()
    d.campo_final.setValue(2500)
    assert not d.boton_firmar.isEnabled() and "110" in d.label_prevision.text()
    d.campo_final.setValue(200)
    assert not d.boton_firmar.isEnabled()


def test_dialogo_recarga_bloqueado_por_prueba_hidraulica(app):
    from app.ui.era_view import DialogoRecargaEra

    d = DialogoRecargaEra(_cilindro(estado_prueba="VENCIDA"), "Agustín", lambda *a: None)
    assert not d.boton_firmar.isEnabled() and "VENCIDA" in d.label_bloqueo.text()


def test_dialogo_cilindro_bar_y_validacion(app):
    from app.ui.era_view import DialogoCilindro

    d = DialogoCilindro(_jerarquia())
    assert d.campo_nominal.value() == 2216
    d.combo_unidad.setCurrentIndex(d.combo_unidad.findData("BAR"))
    assert d.campo_nominal.value() == 300
    d._aceptar()
    assert "serie" in d.label_error.text()
    d.campo_serie.setText("sn9")
    datos = d.datos()
    assert datos["numero_serie"] == "SN9" and datos["unidad_presion"] == "BAR" and datos["ubicacion_id"] == "u1"
    assert "conservar_codigo" not in datos


def test_listado_de_cilindros(app):
    from app.ui.era_view import DialogoCilindrosEra

    d = DialogoCilindrosEra(5, "BOMBERO", "Ana")
    d.mostrar([_cilindro(), _cilindro(item_id="c2", codigo_qr="DEP-02", numero_serie="SN2",
                                      estado_prueba="POR_VENCER")])
    assert d.tabla.rowCount() == 2 and d.boton_nuevo.isHidden()
    d.campo_buscar.setText("sn2")
    assert [c.codigo_qr for c in d.visibles()] == ["DEP-02"]
    assert d._buscar_local("https://x.io/movil/?c=A1-08").numero_serie == "SN1"


# -- Ficha: preventivos y semáforo -----------------------------------------------------------

def _ficha():
    item = item_desde_fila({"id": "v1", "codigo_qr": "A1", "nombre": "Autobomba 1", "categoria": "VEHICULO",
                            "ubicacion": "Autobomba 1", "estado": "OPERATIVO", "activo": True,
                            "fecha_alta": "2026-12-01T10:00:00+00:00", "updated_at": "2026-12-01T10:00:00+00:00"})
    estado = ms.estado_item_desde_fila({"id": "v1", "codigo_qr": "A1", "nombre": "Autobomba 1",
                                        "categoria": "VEHICULO", "ubicacion": "x", "estado": "OPERATIVO",
                                        "estado_general": "OPERATIVO",
                                        "por_frecuencia": {"SEMANAL": {"total": 1, "por_vencer": 1}}})
    tarea = ms.tarea_item_desde_fila({"tarea_id": "t1", "frecuencia": "SEMANAL", "titulo": "Bomba",
                                      "estado_tarea": "POR_VENCER", "semaforo": "AMARILLO",
                                      "dias_transcurridos": 6, "ultima_fecha": "2026-11-27T12:00:00+00:00"})
    return ms.FichaActivo(item=item, estado=estado, tareas=[tarea])


def test_ficha_muestra_semaforo_y_preventivos(app):
    from app.ui.mantenimiento_view import DialogoFichaActivo

    d = DialogoFichaActivo(_ficha(), ms.MantenimientoCliente, operador_id=4, operador_nombre="Ana")
    preventivo = ms.preventivo_item_desde_fila({
        "item_id": "v1", "preventivo_id": "p1", "titulo": "Service motor", "medidor": "ODOMETRO_KM",
        "intervalo": 10000, "aviso_antes": 1000, "estado": "VENCIDA", "semaforo": "ROJO", "restante": -200,
        "ultima_fecha": "2026-01-01T12:00:00+00:00"})
    lectura = ms.LecturaMedidor("v1", "ODOMETRO_KM", 20200, None, "Ana")
    d.mostrar_extras({"preventivos": [preventivo], "lecturas": [lectura], "cilindro": None})
    assert d.botones_service["p1"].objectName() == "botonPrimarioRojo" and d.boton_lectura.isEnabled()
    textos = [w.text() for w in d.findChildren(type(d.botones_revision["SEMANAL"]).__mro__[0])]
    assert any("Registrar service" in t for t in textos)


def test_ficha_de_cilindro_ofrece_recarga(app):
    from app.ui.mantenimiento_view import DialogoFichaActivo

    d = DialogoFichaActivo(_ficha(), ms.MantenimientoCliente, operador_id=4, operador_nombre="Ana")
    d.mostrar_extras({"cilindro": _cilindro()})
    assert d.boton_recarga.isEnabled()
    d.mostrar_extras({"cilindro": _cilindro(vida_util_vencida=True)})
    assert not d.boton_recarga.isEnabled() and "vida útil" in d.boton_recarga.toolTip()


def test_semaforo_y_dias_de_la_cadencia(app):
    from app.ui.mantenimiento_view import dias_cadencia, semaforo_cadencia

    ficha = _ficha()
    assert semaforo_cadencia(ficha.tareas, "SEMANAL", "AL_DIA") == "AMARILLO"
    assert semaforo_cadencia([], "MENSUAL", "VENCIDA") == "ROJO"
    assert dias_cadencia(ficha.tareas, "SEMANAL") == 6


def test_lectura_menor_requiere_correccion_con_motivo(app):
    from app.ui.mantenimiento_view import DialogoLecturaMedidor

    d = DialogoLecturaMedidor([ms.LecturaMedidor("v1", "ODOMETRO_KM", 1000, None, None)], puede_corregir=True)
    assert d.campo_valor.value() == 1000 and d.boton_firmar.isEnabled()
    d.campo_valor.setValue(900)
    assert not d.boton_firmar.isEnabled() and "menor" in d.label_actual.text()
    d.check_correccion.setChecked(True)
    assert not d.boton_firmar.isEnabled()
    d.campo_motivo.setText("Odómetro reemplazado")
    assert d.boton_firmar.isEnabled()
    assert d.datos() == ("ODOMETRO_KM", 900, True, "Odómetro reemplazado")
    sin_permiso = DialogoLecturaMedidor([], puede_corregir=False)
    assert sin_permiso.check_correccion.isHidden()


def test_dialogo_semaforos_detecta_cambios(app):
    from app.ui.mantenimiento_view import DialogoSemaforos

    d = DialogoSemaforos([ms.Frecuencia("SEMANAL", 5, 8), ms.Frecuencia("MENSUAL", 25, 30)], lambda *a: None)
    assert d.cambios() == []
    d.campos["SEMANAL"][1].setValue(9)
    assert d.cambios() == [("SEMANAL", 5, 9)]

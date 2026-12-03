"""Importación masiva del inventario desde Excel: parser, validación y llamada a la RPC."""

from unittest import mock

import pytest
from openpyxl import Workbook

from app.services.inventario_importador import (
    PlanillaInvalida,
    codigo_ubicacion,
    leer_planilla,
    proponer_ubicaciones,
    separar_cantidad,
    tipo_ubicacion,
    validar_filas,
)
from app.services.inventario_service import InventarioCliente, InventarioError
from app.services.supabase_client import SupabaseCredenciales

pytestmark = pytest.mark.rapido

ENCABEZADO = ["ubicacion_principal", "sub_ubicacion", "codigo_correlativo", "descripcion_item", "numero_serie",
              "categoria_activo", None, "INSTRUCCIONES — no escribir de la G en adelante"]


def _excel(tmp_path, filas, hoja="inventario", encabezado=ENCABEZADO):
    libro = Workbook()
    ws = libro.active
    ws.title = hoja
    ws.append(encabezado)
    for fila in filas:
        ws.append(fila)
    ruta = tmp_path / "Inventario_General_FireStation.xlsx"
    libro.save(ruta)
    return ruta


def _fila(n, **kw):
    base = {"ubicacion_principal": "MAN TGM-250", "sub_ubicacion": "Cabina", "codigo_correlativo": None,
            "descripcion_item": "Hacha", "numero_serie": None, "categoria_activo": "Herramienta"}
    base.update(kw)
    return n, base


def test_lee_la_planilla_ignora_columnas_g_en_adelante_y_filas_vacias(tmp_path):
    ruta = _excel(tmp_path, [
        ["DAF (Incendio-Rescate)", "Cabina delantera", "daf-c1.1", "Handy Yaesu FT-270 (x2)", 12345, "Comunicaciones",
         None, "Planilla exclusiva de administradores"],
        [None] * 6 + [None, "No modificar los encabezados"],
        ["Cuartel Central - Depósito", "General", None, "Cinta de peligro (varias)", None, "equipamiento"],
        ["DAF (Incendio-Rescate)", "Cabina delantera", "DAF-C1.3", "Dea", None, "Medicina"],
    ])
    plan = leer_planilla(ruta)
    assert [f.fila for f in plan.filas] == [2, 4, 5]
    handy, cinta, dea = plan.filas
    assert (handy.codigo, handy.nombre, handy.cantidad, handy.numero_serie, handy.categoria) == \
        ("DAF-C1.1", "Handy Yaesu FT-270", 2, "12345", "COMUNICACIONES")
    assert (cinta.codigo, cinta.nombre, cinta.cantidad, cinta.categoria) == \
        (None, "Cinta de peligro (varias)", 1, "EQUIPAMIENTO")
    assert dea.categoria == "MEDICO"
    assert len(plan.huella) == 64 and plan.archivo == "Inventario_General_FireStation.xlsx"
    assert [(u.nombre, u.codigo, u.tipo) for u in plan.ubicaciones] == [
        ("DAF (Incendio-Rescate)", "DAF", "MOVIL"), ("Cuartel Central - Depósito", "CCD", "DEPOSITO")]


def test_junta_todos_los_errores_con_su_numero_de_fila():
    with pytest.raises(PlanillaInvalida) as error:
        validar_filas([
            _fila(2, codigo_correlativo="M250-C1.1"),
            _fila(3, sub_ubicacion=None),
            _fila(4, categoria_activo="Vehículo"),
            _fila(5, codigo_correlativo="M250 C1"),
            _fila(9, codigo_correlativo="m250-c1.1"),
        ])
    filas = [f for f, _ in error.value.errores]
    assert filas == [3, 4, 5, 9]
    texto = str(error.value)
    assert "Fila 3: falta sub_ubicacion" in texto
    assert "Fila 4: categoria_activo «Vehículo» inválida" in texto
    assert "Fila 9: el código M250-C1.1 ya está en la fila 2" in texto


def test_planilla_sin_hoja_o_con_encabezados_tocados(tmp_path):
    with pytest.raises(PlanillaInvalida, match="hoja «inventario»"):
        leer_planilla(_excel(tmp_path, [], hoja="Hoja1"))
    tocado = ["ubicacion", "sub_ubicacion", "codigo_correlativo", "descripcion_item", "numero_serie", "categoria"]
    with pytest.raises(PlanillaInvalida, match="ubicacion_principal, categoria_activo"):
        leer_planilla(_excel(tmp_path, [["A", "B", None, "C", None, "EPP"]], encabezado=tocado))
    with pytest.raises(PlanillaInvalida, match="no tiene filas"):
        leer_planilla(_excel(tmp_path, []))


def test_cantidad_codigos_y_tipos_de_ubicacion():
    assert separar_cantidad("Guia Mat-Pel Gre (2008 Y 2020) (x2)") == ("Guia Mat-Pel Gre (2008 Y 2020)", 2)
    assert separar_cantidad("Guantes de nitrilo (varios)") == ("Guantes de nitrilo (varios)", 1)
    assert codigo_ubicacion("MAN TGM-250", ["M250-P3.1", "M250-C1.2", "OTRO-1"]) == "M250"
    assert codigo_ubicacion("Cuartel Central") == "CC"
    assert tipo_ubicacion("Ford Ranger") == "MOVIL" and tipo_ubicacion("Cuartel Central - Depósito") == "DEPOSITO"
    filas = validar_filas([_fila(2, ubicacion_principal="Cuartel Central"),
                          _fila(3, ubicacion_principal="Cisterna Central")])
    assert [u.codigo for u in proponer_ubicaciones(filas)] == ["CC", "CC2"]


def _cliente(respuesta):
    session = mock.Mock()
    session.headers = {}
    resp = mock.Mock(status_code=200, content=b"x")
    resp.json.return_value = respuesta
    resp.raise_for_status.return_value = None
    session.request.return_value = resp
    return InventarioCliente(SupabaseCredenciales("https://x.supabase.co", "k"), session=session), session


def _plan(tmp_path):
    return leer_planilla(_excel(tmp_path, [["MAN TGM-250", "Cabina", "M250-C1.1", "Dea", None, "Medicina"],
                                           ["MAN TGM-250", "Cajón N° 5", None, "Pala (x3)", "S-1", "Herramienta"]]))


def test_importar_manda_todo_en_una_rpc_y_devuelve_el_resumen(tmp_path):
    cliente, session = _cliente({"ok": True, "importacion_id": "imp1", "ubicaciones_creadas": 1,
                                 "sububicaciones_creadas": 2, "items_creados": 2})
    r = cliente.importar(7, "ADMIN", _plan(tmp_path))
    assert (r.ubicaciones_creadas, r.sububicaciones_creadas, r.items_creados) == (1, 2, 2)
    assert session.request.call_count == 1
    metodo, url = session.request.call_args.args
    assert metodo == "POST" and url.endswith("/rpc/rpc_inventario_importar")
    cuerpo = session.request.call_args.kwargs["json"]
    assert cuerpo["p_operador_id"] == 7 and cuerpo["p_archivo"] == "Inventario_General_FireStation.xlsx"
    assert cuerpo["p_filas"][1] == {"fila": 3, "ubicacion": "MAN TGM-250", "sububicacion": "Cajón N° 5",
                                    "codigo": None, "nombre": "Pala", "categoria": "HERRAMIENTA",
                                    "numero_serie": "S-1", "cantidad": 3}
    assert cuerpo["p_ubicaciones"] == [{"nombre": "MAN TGM-250", "codigo": "M250", "tipo": "MOVIL"}]


def test_importar_rechazos_fila_de_la_base_y_sin_admin(tmp_path):
    plan = _plan(tmp_path)
    cliente, _ = _cliente({"ok": False, "motivo": "FILA_INVALIDA", "fila": 3,
                           "detalle": "el código M250-C1.1 ya existe en el inventario"})
    with pytest.raises(InventarioError, match=r"^Fila 3: el código M250-C1.1 ya existe.*No se importó nada"):
        cliente.importar(7, "ADMIN", plan)
    cliente, session = _cliente({"ok": True})
    with pytest.raises(InventarioError):
        cliente.importar(7, "BOMBERO", plan)
    session.request.assert_not_called()

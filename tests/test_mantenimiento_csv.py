"""Tareas de mantenimiento desde / hacia CSV (formato Tareas_Mantenimiento_FireStation.csv).

La escritura atómica, el rechazo en la base y la reimportación sin pérdida de
historial se prueban en SQL: supabase/tests/mantenimiento_tareas_csv.sql
(tools/pglite_migraciones: npm test)."""

from unittest import mock

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from app.services import mantenimiento_csv as mc
from app.services.mantenimiento_csv import COLUMNAS, CsvInvalido, Unidad
from app.services.mantenimiento_service import MantenimientoCliente, MantenimientoError, plantilla_desde_fila
from app.services.supabase_client import SupabaseCredenciales

pytestmark = pytest.mark.rapido

UNIDADES = [Unidad("u1", "M250", "MAN TGM-250"), Unidad("u2", "F100", "Ford F-100"),
            Unidad("u3", "CCD", "Cuartel Central - Depósito")]
ENCABEZADO = ",".join(COLUMNAS)


def _csv(*filas, sep=",", bom=True, encabezado=None) -> bytes:
    texto = "\r\n".join([encabezado or ENCABEZADO.replace(",", sep), *filas]) + "\r\n"
    return texto.encode("utf-8-sig" if bom else "utf-8")


FILA_SEMANAL = ('M250-S-01,MAN TGM-250,Semanal,7,Crítica,2,1. Vehículo,Cabina,Nivel de combustible,'
                '"Tablero en 3/4 o más. Si está por debajo, cargar.",2,Última realización')
FILA_ANUAL = ('M250-A-04,MAN TGM-250,Programada – Anual,365,Crítica,45,1. Vehículo,Documentación,VTV / RTO,'
              'Vencimiento según oblea.,,Fecha de certificado/sello')
FILA_DEPOSITO = ('DEP-M-01,Cuartel Central – Depósito,Mensual,30,Media,5,11. Extintores,Depósito,Extintores,'
                 'Manómetro en verde.,5,Última realización')


def _errores(contenido: bytes, unidades=UNIDADES) -> CsvInvalido:
    with pytest.raises(CsvInvalido) as e:
        mc.leer_contenido(contenido, "t.csv", unidades)
    return e.value


# -- Parser ------------------------------------------------------------------------

@pytest.mark.parametrize("sep", [",", ";"])
@pytest.mark.parametrize("bom", [True, False])
def test_lee_formato_exacto_con_coma_o_punto_y_coma_con_o_sin_bom(sep, bom):
    filas = [f if sep == "," else _a_punto_y_coma(f) for f in (FILA_SEMANAL, FILA_ANUAL, FILA_DEPOSITO)]
    plan = mc.leer_contenido(_csv(*filas, sep=sep, bom=bom), "Tareas.csv", UNIDADES)
    assert plan.separador == sep and len(plan.filas) == 3
    semanal, anual, deposito = plan.filas
    assert semanal.datos() == {
        "fila": 2, "codigo": "M250-S-01", "unidad": "MAN TGM-250", "frecuencia": "SEMANAL",
        "frecuencia_etiqueta": "Semanal", "plazo_dias": 7, "prioridad": "CRITICA", "amarillo_dias": 2,
        "bloque": "1. Vehículo", "ubicacion_detalle": "Cabina", "titulo": "Nivel de combustible",
        "descripcion": "Tablero en 3/4 o más. Si está por debajo, cargar.", "tiempo_estimado_min": 2,
        "vence_desde": "ULTIMA_REALIZACION"}
    assert anual.programada and anual.frecuencia_etiqueta == "Programada – Anual"
    assert anual.tiempo_estimado_min is None and anual.vence_desde == "FECHA_CERTIFICADO"
    # Guion largo vs corto: es la unidad vigente (y se manda su nombre del sistema).
    assert deposito.unidad == "Cuartel Central - Depósito" and deposito.ubicacion_id == "u3"
    assert plan.huella == mc.huella_bytes(_csv(*filas, sep=sep, bom=bom))


def _a_punto_y_coma(fila: str) -> str:
    import csv
    import io

    celdas = next(csv.reader([fila]))
    salida = io.StringIO()
    csv.writer(salida, delimiter=";", lineterminator="").writerow(celdas)
    return salida.getvalue()


def test_normalizar_unidad_igual_que_la_base():
    assert mc.normalizar_unidad("Cuartel Central – Depósito") == mc.normalizar_unidad(" cuartel  central - Depósito ")
    assert mc.normalizar_unidad(" MAN TGM—250 ") == "man tgm-250" == mc.normalizar_unidad("MAN TGM - 250")
    assert mc.resolver_unidad("m250", UNIDADES).nombre == "MAN TGM-250"      # por código
    assert mc.resolver_unidad("MAN TGM-999", UNIDADES) is None


@pytest.mark.parametrize("valor, esperado", [
    ("Semanal", ("SEMANAL", "Semanal")), ("MENSUAL", ("MENSUAL", "Mensual")), ("Diaria", ("DIARIA", "Diaria")),
    ("Programada – 5 años", ("PROGRAMADA", "Programada – 5 años")),
    ("Programada - Semestral", ("PROGRAMADA", "Programada – Semestral")),
    ("programada—Trimestral", ("PROGRAMADA", "Programada – Trimestral")),
    ("Programada", (None, None)), ("Quincenal", (None, None)), ("", (None, None)),
])
def test_frecuencias(valor, esperado):
    assert mc.frecuencia_desde_csv(valor) == esperado


def test_unidad_inexistente_rechaza_con_fila_y_unidades_vigentes():
    e = _errores(_csv(FILA_SEMANAL, FILA_SEMANAL.replace("M250-S-01,MAN TGM-250", "M290-S-01,MAN TGM-290"),
                      FILA_SEMANAL.replace("M250-S-01,MAN TGM-250", "F-S-01,Ford F100")))
    assert [f for f, _ in e.errores] == [3, 4]
    assert "la unidad «MAN TGM-290» no existe o no está vigente" in e.errores[0][1]
    assert "¿Quisiste decir «Ford F-100»?" in e.errores[1][1]
    assert e.unidades_invalidas == ["MAN TGM-290", "Ford F100"]
    assert e.unidades_disponibles == ["MAN TGM-250", "Ford F-100", "Cuartel Central - Depósito"]
    assert "Unidades vigentes: MAN TGM-250, Ford F-100, Cuartel Central - Depósito" in str(e)


def test_unidad_dada_de_baja_no_es_vigente():
    # Las unidades de baja no llegan a la lista (unidades_vigentes filtra activo): sin unidades, todo se rechaza.
    e = _errores(_csv(FILA_SEMANAL), unidades=[])
    assert "no existe o no está vigente" in e.errores[0][1]
    assert "cargá primero el inventario" in str(e)


def test_reporta_todos_los_errores_con_su_fila():
    malas = [
        FILA_SEMANAL,
        FILA_SEMANAL,                                                             # 3: ID repetido
        FILA_SEMANAL.replace("M250-S-01", "X-2").replace(",7,Crítica,2,", ",0,Urgente,-1,"),  # 4: 3 errores
        FILA_SEMANAL.replace("M250-S-01", "X-3").replace(",Nivel de combustible,", ",,"),     # 5: sin tarea
        FILA_SEMANAL.replace("M250-S-01", "X-4").replace(",7,Crítica,2,", ",7,Alta,7,"),      # 6: amarillo >= plazo
        FILA_SEMANAL.replace("M250-S-01", "X-5").replace("Última realización", "Cuando sea"),  # 7
        FILA_SEMANAL.replace("M250-S-01", "X 6"),                                 # 8: ID inválido
        FILA_SEMANAL.replace("M250-S-01", "X-7").replace(",2,Última", ",dos,Última"),          # 9: tiempo
    ]
    e = _errores(_csv(*malas))
    por_fila = {}
    for fila, msg in e.errores:
        por_fila.setdefault(fila, []).append(msg)
    assert "repetido (ya aparece en la fila 2)" in por_fila[3][0]
    assert len(por_fila[4]) == 3 and any("Plazo" in m for m in por_fila[4]) and any("Prioridad" in m for m in por_fila[4])
    assert por_fila[5] == ["falta la Tarea"]
    assert "menor que el Plazo" in por_fila[6][0]
    assert "Vence desde inválido" in por_fila[7][0]
    assert "ID inválido" in por_fila[8][0]
    assert "Tiempo est. (min) no es un número" in por_fila[9][0]


def test_fila_cuenta_lineas_reales_con_textos_multilinea_y_omite_comentarios():
    multilinea = FILA_SEMANAL.replace('"Tablero en 3/4 o más.', '"Tablero en 3/4\no más.')
    contenido = _csv("#;comentario", multilinea, "", FILA_SEMANAL.replace("M250-S-01", "X-1").replace(",7,", ",x,"))
    e = _errores(contenido)
    assert e.errores[0][0] == 6       # encabezado 1, comentario 2, multilínea 3-4, vacía 5


def test_encabezados_distintos_o_desordenados_explican_que_falta():
    e = _errores(_csv(FILA_SEMANAL, encabezado=ENCABEZADO.replace("Prioridad", "Prio")))
    assert "Faltan: Prioridad" in str(e) and "No reconocidas: Prio" in str(e)
    columnas = list(COLUMNAS)
    columnas[0], columnas[1] = columnas[1], columnas[0]
    assert "otro orden" in str(_errores(_csv(FILA_SEMANAL, encabezado=",".join(columnas))))
    assert "separador" in str(_errores(_csv(FILA_SEMANAL, encabezado=ENCABEZADO.replace(",", "|"))))


def test_rechaza_archivo_que_no_es_utf8():
    e = _errores(ENCABEZADO.encode("utf-8") + "\r\nM-1,Ñandú,".encode("cp1252"))
    assert "UTF-8" in str(e)


def test_sin_tareas():
    assert "no tiene tareas" in str(_errores(_csv("#comentario")))


# -- Plantilla ----------------------------------------------------------------------

def test_plantilla_sin_tareas_tiene_encabezados_ejemplos_comentados_y_unidades():
    datos = mc.generar_plantilla(UNIDADES)
    assert datos.startswith(b"\xef\xbb\xbf")
    texto = datos.decode("utf-8-sig")
    assert texto.splitlines()[0] == ";".join(COLUMNAS)
    for u in UNIDADES:
        assert f"#;{u.nombre};UNIDAD VIGENTE (código {u.codigo})" in texto
    assert "#EJ-S-01;MAN TGM-250;Semanal" in texto
    # Los ejemplos y comentarios no se importan.
    assert "no tiene tareas" in str(_errores(datos))
    # Quitando el «#» de un ejemplo, la plantilla se importa tal cual.
    plan = mc.leer_contenido(datos.replace(b"#EJ-S-01", b"M250-S-99"), "p.csv", UNIDADES)
    assert [f.codigo for f in plan.filas] == ["M250-S-99"] and plan.separador == ";"


def test_plantilla_con_tareas_actuales_ida_y_vuelta():
    tareas = [
        {"codigo_externo": "M250-S-01", "ubicacion_id": "u1", "frecuencia": "SEMANAL", "frecuencia_etiqueta": "Semanal",
         "plazo_dias": 7, "amarillo_dias": 2, "prioridad": "CRITICA", "critica": True, "bloque": "1. Vehículo",
         "ubicacion_detalle": "Cabina", "titulo": "Nivel de combustible", "descripcion": "Tablero; 3/4 o más, ñ",
         "tiempo_estimado_min": 2, "vence_desde": "ULTIMA_REALIZACION"},
        {"codigo_externo": "DEP-A-01", "ubicacion_id": "u3", "frecuencia_etiqueta": "Programada – 5 años",
         "intervalo_dias": 1825, "aviso_dias": 90, "prioridad": "ALTA", "critica": False, "bloque": None,
         "ubicacion_detalle": None, "titulo": "Prueba hidráulica", "descripcion": None,
         "tiempo_estimado_min": None, "vence_desde": "FECHA_CERTIFICADO"},
        {"codigo_externo": "VIEJA-1", "ubicacion_id": "u-baja", "frecuencia": "MENSUAL", "titulo": "De baja"},
    ]
    datos = mc.generar_plantilla(UNIDADES, tareas)
    assert b"#EJ-" not in datos and b"VIEJA-1" not in datos      # sin ejemplos; la unidad de baja no se exporta
    plan = mc.leer_contenido(datos, "p.csv", UNIDADES)
    assert [(f.codigo, f.frecuencia, f.plazo_dias, f.amarillo_dias, f.prioridad, f.ubicacion_id) for f in plan.filas] == [
        ("DEP-A-01", "PROGRAMADA", 1825, 90, "ALTA", "u3"), ("M250-S-01", "SEMANAL", 7, 2, "CRITICA", "u1")]
    assert plan.filas[1].descripcion == "Tablero; 3/4 o más, ñ"
    assert plan.filas[0].frecuencia_etiqueta == "Programada – 5 años" and plan.filas[0].vence_desde == "FECHA_CERTIFICADO"
    assert plan.nuevas_y_existentes(["m250-s-01"]) == (1, 1)


# -- Cliente -----------------------------------------------------------------------

def _cliente(respuestas):
    session = mock.Mock()
    session.headers = {}
    resps = []
    for r in respuestas:
        resp = mock.Mock(status_code=200, content=b"x")
        resp.json.return_value = r
        resp.raise_for_status.return_value = None
        resps.append(resp)
    session.request.side_effect = resps
    return MantenimientoCliente(SupabaseCredenciales("https://x.supabase.co", "k"), session=session), session


def _plan():
    return mc.leer_contenido(_csv(FILA_SEMANAL, FILA_ANUAL), "Tareas.csv", UNIDADES)


def test_importar_solo_admin_y_sin_salir_a_la_red():
    cliente, session = _cliente([])
    with pytest.raises(MantenimientoError, match="Administrador"):
        cliente.importar_tareas_csv(4, "BOMBERO", _plan())
    with pytest.raises(MantenimientoError):
        cliente.importar_tareas_csv(None, "ADMIN", _plan())
    session.request.assert_not_called()


def test_importar_arma_la_rpc_y_resume():
    cliente, session = _cliente([{"ok": True, "importacion_id": "imp1", "filas": 2, "creadas": 1, "actualizadas": 1,
                                  "sin_cambios": 0, "movidas": 0, "activos_unidad_creados": 1}])
    plan = _plan()
    r = cliente.importar_tareas_csv(4, "ADMIN", plan)
    assert session.request.call_args.args[1].endswith("/rpc/rpc_mantenimiento_importar_tareas")
    cuerpo = session.request.call_args.kwargs["json"]
    assert cuerpo["p_operador_id"] == 4 and cuerpo["p_archivo"] == "Tareas.csv" and cuerpo["p_huella_archivo"] == plan.huella
    assert [f["codigo"] for f in cuerpo["p_filas"]] == ["M250-S-01", "M250-A-04"]
    assert r.creadas == 1 and r.actualizadas == 1 and "activo propio" in r.texto() and "historial" in r.texto()


def test_importar_rechazo_de_la_base_trae_filas_y_unidades():
    cliente, _ = _cliente([{"ok": False, "motivo": "FILA_INVALIDA", "fila": 2, "detalle": "x",
                            "errores": [{"fila": 2, "detalle": "la unidad «MAN TGM-250» no existe o no está vigente",
                                         "unidad": "MAN TGM-250"}],
                            "unidades_disponibles": [{"codigo": "F100", "nombre": "Ford F-100"}]}])
    with pytest.raises(CsvInvalido) as e:
        cliente.importar_tareas_csv(4, "ADMIN", _plan())
    assert e.value.errores[0] == (2, "la unidad «MAN TGM-250» no existe o no está vigente")
    assert e.value.unidades_disponibles == ["Ford F-100"] and "No se importó nada" in str(e.value)


def test_plantilla_csv_lee_unidades_vigentes_y_tareas():
    cliente, session = _cliente([
        [{"id": "u1", "codigo": "M250", "nombre": "MAN TGM-250", "activo": True},
         {"id": "u9", "codigo": "VJ", "nombre": "Vieja", "activo": False}],
        [{"codigo_externo": "M250-S-01", "ubicacion_id": "u1", "frecuencia": "SEMANAL", "plazo_dias": 7,
          "amarillo_dias": 2, "prioridad": "ALTA", "titulo": "Aceite", "vence_desde": "ULTIMA_REALIZACION"}],
        [],
    ])
    texto = cliente.plantilla_csv().decode("utf-8-sig")
    assert "M250-S-01;MAN TGM-250;Semanal;7;Alta;2" in texto
    assert "UNIDAD VIGENTE" in texto and "Vieja" not in texto
    rutas = [c.args[1] for c in session.request.call_args_list]
    assert rutas[0].endswith("/vw_inventario_ubicaciones") and rutas[1].endswith("/vw_mantenimiento_tareas")
    assert session.request.call_args_list[1].kwargs["params"]["codigo_externo"] == "not.is.null"


def test_plantilla_de_unidad_muestra_alcance():
    t = plantilla_desde_fila({"id": "t1", "titulo": "Aceite", "frecuencia": "SEMANAL", "ubicacion_id": "u1",
                              "ubicacion_nombre": "MAN TGM-250", "codigo_externo": "M250-S-02"})
    assert t.alcance == "Unidad: MAN TGM-250" and t.codigo_externo == "M250-S-02"


# -- Vista -------------------------------------------------------------------------

@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


class _ClienteFalso:
    importados = []

    def plantillas(self):
        return [plantilla_desde_fila({"id": "t1", "titulo": "Aceite", "frecuencia": "SEMANAL", "ubicacion_id": "u1",
                                      "ubicacion_nombre": "MAN TGM-250", "codigo_externo": "M250-S-02"})]

    def unidades_vigentes(self):
        return UNIDADES

    def tareas_csv_actuales(self):
        return [{"codigo_externo": "M250-S-01"}]

    def plantilla_csv(self):
        return mc.generar_plantilla(UNIDADES)

    def importar_tareas_csv(self, op, rol, plan):
        self.importados.append((op, rol, [f.codigo for f in plan.filas]))
        return mc.ResultadoImportacionCsv("imp", len(plan.filas), 1, 1, 0, 0, 0)


def _dialogo(app, rol):
    from app.ui.mantenimiento_view import DialogoPlantillas

    with mock.patch.object(DialogoPlantillas, "_cargar"):
        d = DialogoPlantillas(_ClienteFalso, 7, rol)
    d._ejecutar = lambda f, ok, err: ok(f())   # sin hilos
    return d


def test_botones_csv_por_rol(app):
    admin, bombero = _dialogo(app, "ADMIN"), _dialogo(app, "BOMBERO")
    assert not admin.boton_importar_csv.isHidden() and not admin.boton_plantilla_csv.isHidden()
    assert bombero.boton_importar_csv.isHidden() and not bombero.boton_plantilla_csv.isHidden()
    with mock.patch("app.ui.mantenimiento_view.QFileDialog.getOpenFileName") as abrir:
        bombero.importar_csv()
    abrir.assert_not_called()


def test_descargar_plantilla_guarda_utf8_con_bom(app, tmp_path):
    d = _dialogo(app, "BOMBERO")
    destino = tmp_path / "plantilla.csv"
    with mock.patch("app.ui.mantenimiento_view.QFileDialog.getSaveFileName", return_value=(str(destino), "")), \
            mock.patch("app.ui.mantenimiento_view.QMessageBox.information") as aviso:
        d.descargar_plantilla_csv()
    assert destino.read_bytes().startswith(b"\xef\xbb\xbf" + ";".join(COLUMNAS).encode())
    aviso.assert_called_once()


def test_importar_valida_confirma_e_importa(app, tmp_path):
    archivo = tmp_path / "Tareas.csv"
    archivo.write_bytes(_csv(FILA_SEMANAL, FILA_ANUAL))
    d = _dialogo(app, "ADMIN")
    _ClienteFalso.importados.clear()
    with mock.patch("app.ui.mantenimiento_view.QFileDialog.getOpenFileName", return_value=(str(archivo), "")), \
            mock.patch("app.ui.mantenimiento_view.QMessageBox.question",
                       return_value=QMessageBox.StandardButton.Yes) as pregunta, \
            mock.patch("app.ui.mantenimiento_view.QMessageBox.information") as aviso, \
            mock.patch.object(d, "_cargar"):
        d.importar_csv()
    texto = pregunta.call_args.args[2]
    assert "2 tarea(s) válidas" in texto and "1 nueva(s) y 1 que ya existen" in texto and "MAN TGM-250: 2" in texto
    assert _ClienteFalso.importados == [(7, "ADMIN", ["M250-S-01", "M250-A-04"])]
    assert "Tareas importadas" in aviso.call_args.args[1] and d.cambio


def test_importar_con_errores_no_llama_a_la_base(app, tmp_path):
    archivo = tmp_path / "Tareas.csv"
    archivo.write_bytes(_csv(FILA_SEMANAL.replace("MAN TGM-250", "MAN TGM-999")))
    d = _dialogo(app, "ADMIN")
    _ClienteFalso.importados.clear()
    with mock.patch("app.ui.mantenimiento_view.QFileDialog.getOpenFileName", return_value=(str(archivo), "")), \
            mock.patch.object(d, "mostrar_errores_csv") as errores, \
            mock.patch("app.ui.mantenimiento_view.QMessageBox.question") as pregunta:
        d.importar_csv()
    error = errores.call_args.args[0]
    assert isinstance(error, CsvInvalido) and error.unidades_invalidas == ["MAN TGM-999"]
    pregunta.assert_not_called()
    assert _ClienteFalso.importados == []


def test_editor_conserva_el_alcance_por_unidad(app):
    from app.ui.mantenimiento_view import DialogoEditarTarea

    tarea = _ClienteFalso().plantillas()[0]
    d = DialogoEditarTarea([("i1", "Hacha · A1-01")], tarea)
    assert d.radio_unidad.isChecked() and d.datos()["ubicacion_id"] == "u1"
    assert d.datos()["categoria"] is None and d.datos()["item_id"] is None
    d.radio_item.setChecked(True)
    assert d.datos()["ubicacion_id"] is None and d.datos()["item_id"] == "i1"
    nueva = DialogoEditarTarea([], None)
    assert nueva.radio_unidad.isHidden() and nueva.datos()["ubicacion_id"] is None

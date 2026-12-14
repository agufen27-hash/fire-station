"""Roles flexibles en la dotación (Jefe = chofer, Autorizó también
interviniente), combos de móviles leídos de la base al desplegarse y
bitácora de mantenimiento por móvil. Sin MainWindow."""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import app.db as db
from app.core.catalogos import Movil as MovilRuba, obtener_catalogos_ruba, obtener_padron
from app.models import MantenimientoMovil, Movil
from app.services import bitacora_movil
from app.services.bitacora_movil import Intervencion
from app.services.ruba_payload import PersonaRuba, UnidadServicio, aplanar_unidades
from app.ui.dotaciones_widgets import SUFIJO_SIN_ID_RUBA, PanelDotaciones, PanelPersonalBase, personas_repetidas
from app.ui.main_window import MainWindow
from app.ui.participacion_widgets import SelectorBombero

pytestmark = pytest.mark.rapido


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def base_temporal(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}", future=True)
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(db, "SessionLocal", sessionmaker(bind=engine, autoflush=False, expire_on_commit=False))
    db.init_db()
    yield engine
    engine.dispose()


@pytest.fixture(scope="module")
def padron():
    return obtener_padron().bomberos


@pytest.fixture
def panel(qapp, padron):
    return PanelDotaciones(obtener_catalogos_ruba().moviles, padron)


def _dotacion(n, chofer=None, jefe=None, bomberos=()):
    return {"numero": n, "chofer_id_ruba": chofer, "jefe_id_ruba": jefe,
            "bomberos": [{"id_ruba": b} for b in bomberos]}


# -- 1. Roles flexibles ------------------------------------------------------------

def test_jefe_y_chofer_de_la_misma_dotacion_es_valido():
    assert personas_repetidas([_dotacion(1, chofer=10, jefe=10)], {"apresto": []}) == []


def test_jefe_de_una_dotacion_y_chofer_de_otra_es_valido():
    unidades = [_dotacion(1, chofer=10, jefe=11), _dotacion(2, chofer=12, jefe=10)]
    assert personas_repetidas(unidades, {"apresto": []}) == []


@pytest.mark.parametrize("unidades, base", [
    ([_dotacion(1, chofer=10, jefe=11), _dotacion(2, chofer=10, jefe=12)], {"apresto": []}),  # chofer de dos
    ([_dotacion(1, chofer=11, jefe=10), _dotacion(2, chofer=12, jefe=10)], {"apresto": []}),  # Jefe de dos
    ([_dotacion(1, chofer=10, jefe=10), _dotacion(2, chofer=10, jefe=12)], {"apresto": []}),  # tres roles
    ([_dotacion(1, chofer=10, jefe=10, bomberos=[10])], {"apresto": []}),                    # además embarcado
    ([_dotacion(1, chofer=10, jefe=10)], {"operador_1": 10, "apresto": []}),                 # además en base
    ([_dotacion(1, chofer=10, bomberos=[10])], {"apresto": []}),                             # chofer + embarcado
])
def test_otras_repeticiones_siguen_bloqueadas(unidades, base):
    assert len(personas_repetidas(unidades, base)) == 1


def test_panel_no_marca_conflicto_jefe_chofer_pero_si_embarcado(panel, padron):
    persona = padron[0].id_ruba
    u1 = panel.agregar_unidad()
    u1.selector_chofer.set_id_ruba(persona)
    u1.selector_jefe.set_id_ruba(persona)
    panel.revisar_conflictos()
    assert u1.selector_jefe.property("invalido") is not True
    assert u1.label_conflicto.isHidden()
    assert "1 bombero(s)" in panel.label_resumen.text()   # la misma persona cuenta una vez

    fila = u1.agregar_bombero()
    fila.selector.set_id_ruba(persona)
    panel.revisar_conflictos()
    assert fila.selector.property("invalido") is True
    assert not u1.label_conflicto.isHidden()


def test_panel_admite_jefe_de_una_dotacion_y_chofer_de_otra(panel, padron):
    persona, otro = padron[0].id_ruba, padron[1].id_ruba
    u1, u2 = panel.agregar_unidad(), panel.agregar_unidad()
    u1.selector_jefe.set_id_ruba(persona)
    u2.selector_chofer.set_id_ruba(persona)
    u2.selector_jefe.set_id_ruba(otro)
    panel.revisar_conflictos()
    assert u2.selector_chofer.property("invalido") is not True
    assert u1.label_conflicto.isHidden() and u2.label_conflicto.isHidden()
    assert personas_repetidas(panel.datos(), {"apresto": []}) == []

    u2.selector_jefe.set_id_ruba(persona)           # Jefe de dos dotaciones: no
    panel.revisar_conflictos()
    assert u2.selector_jefe.property("invalido") is True


def test_ruba_chofer_de_otra_dotacion_que_es_encargado_figura_una_vez():
    p = PersonaRuba("PÉREZ", "Juan", id_ruba=10)
    otro = PersonaRuba("GÓMEZ", "Ana", id_ruba=11)
    vehiculos, bomberos = aplanar_unidades([UnidadServicio(4326, chofer=otro, jefe=p),
                                            UnidadServicio(4327, chofer=p, jefe=otro)])
    assert [v.chofer for v in vehiculos] == [otro, p]
    assert [(b.persona.id_ruba, b.encargado) for b in bomberos] == [(11, False), (10, True)]


def test_ruba_jefe_que_tambien_es_chofer_queda_como_encargado():
    p = PersonaRuba("PÉREZ", "Juan", id_ruba=10)
    otro = PersonaRuba("GÓMEZ", "Ana", id_ruba=11)
    vehiculos, bomberos = aplanar_unidades([UnidadServicio(4326, chofer=p, jefe=p, embarcados=[otro])])
    assert vehiculos[0].chofer == p
    assert [(b.persona.id_ruba, b.encargado) for b in bomberos] == [(10, True), (11, False)]


def test_quien_autoriza_puede_ir_en_la_dotacion(qapp, padron):
    mando = padron[0].id_ruba
    dotaciones = PanelDotaciones(obtener_catalogos_ruba().moviles, padron)
    u1 = dotaciones.agregar_unidad()
    u1.selector_jefe.set_id_ruba(mando)
    u1.selector_chofer.set_id_ruba(mando)
    autorizo = SelectorBombero(padron)
    autorizo.set_id_ruba(mando)
    ventana = SimpleNamespace(selector_recibio=SelectorBombero(padron), selector_autorizo=autorizo,
                              panel_base=PanelPersonalBase(padron), panel_dotaciones=dotaciones)
    assert MainWindow._validar_personas_del_servicio(ventana) == []


# -- 2. Móviles leídos de la base al desplegar el combo ------------------------------

def test_combo_relee_moviles_al_desplegarse_y_conserva_la_elegida(panel):
    u1 = panel.agregar_unidad()
    u1.combo_movil.setCurrentIndex(u1.combo_movil.findData(4326))
    nueva = MovilRuba(id_ruba=99999, numero="Rojo 99", marca="Iveco", modelo=None, descripcion="Rojo 99")
    pedidos = []

    def proveedor(incluir):
        pedidos.append(incluir)
        return [nueva], ["Rojo 50"]

    panel.proveedor_moviles = proveedor
    u1.combo_movil.showPopup()
    u1.combo_movil.hidePopup()

    assert pedidos == [(4326,)]                              # pide conservar la ya elegida
    assert u1.combo_movil.findData(99999) > 0                # la unidad recién dada de alta aparece
    assert u1.combo_movil.currentData() == 4326              # sin perder la elegida
    indice = u1.combo_movil.findText(f"Rojo 50{SUFIJO_SIN_ID_RUBA}")
    assert indice > 0 and not u1.combo_movil.model().item(indice).isEnabled()
    u2 = panel.agregar_unidad()                              # las dotaciones nuevas ya la ofrecen
    assert u2.combo_movil.findData(99999) > 0


def test_moviles_sin_id_ruba(base_temporal):
    with db.get_session() as session:
        session.add(Movil(nombre_identificador="Rojo 50", activo=True))
        session.add(Movil(nombre_identificador="Rojo 51", activo=False))
    assert db.moviles_sin_id_ruba() == ["Rojo 50"]
    assert all(m.id_ruba is not None for m in db.moviles_para_despacho())


# -- 3. Bitácora de mantenimiento ---------------------------------------------------

def _movil_id() -> int:
    with db.get_session() as session:
        return session.query(Movil).filter(Movil.id_ruba == 4326).one().id


def test_bitacora_alta_listado_resumen_y_edicion(base_temporal):
    movil_id = _movil_id()
    hoy = date.today()
    bitacora_movil.guardar(movil_id, Intervencion(hoy - timedelta(days=30), "Preventivo", "Cambio de aceite",
                                                  kilometraje=120_000, costo=85_000.5, taller="Taller Sur"))
    nuevo = bitacora_movil.guardar(movil_id, Intervencion(hoy, "Correctivo", "Bomba de agua",
                                                          kilometraje=121_500, horas_uso=3400.5))
    filas = bitacora_movil.listar(movil_id)
    assert [f.tipo for f in filas] == ["Correctivo", "Preventivo"]   # la más reciente primero
    r = bitacora_movil.resumen(filas)
    assert (r.intervenciones, r.ultimo_km, r.ultimas_horas, r.costo_total, r.ultima_fecha) == \
        (2, 121_500, 3400.5, 85_000.5, hoy)

    editada = filas[0]
    editada.costo = 40_000.0
    assert bitacora_movil.guardar(movil_id, editada) == nuevo
    assert bitacora_movil.listar(movil_id)[0].costo == 40_000.0
    assert bitacora_movil.eliminar(nuevo) and bitacora_movil.contar(movil_id) == 1


def test_bitacora_valida_los_datos(base_temporal):
    errores = bitacora_movil.validar(Intervencion(date.today() + timedelta(days=1), "Otro", "  ", costo=-1))
    assert len(errores) == 4
    with pytest.raises(ValueError):
        bitacora_movil.guardar(_movil_id(), Intervencion(date.today(), "Preventivo", ""))


def test_eliminar_unidad_borra_su_bitacora(base_temporal):
    with db.get_session() as session:
        movil = Movil(nombre_identificador="Rojo 77", id_ruba=77777, activo=True)
        session.add(movil)
        session.flush()
        movil_id = movil.id
    bitacora_movil.guardar(movil_id, Intervencion(date.today(), "Service oficial", "Service 10.000 km"))
    assert db.eliminar_movil(movil_id) == 0
    with db.get_session() as session:
        assert session.query(MantenimientoMovil).count() == 0


def test_dialogo_bitacora_y_permisos(qapp, base_temporal):
    from app.ui.bitacora_movil_view import DialogoBitacoraMovil, DialogoIntervencion

    movil_id = _movil_id()
    bitacora_movil.guardar(movil_id, Intervencion(date.today(), "Preventivo", "Engrase", costo=1500.0))
    dialogo = DialogoBitacoraMovil(movil_id, puede_registrar=False, puede_editar=False)
    assert dialogo.tabla.rowCount() == 1 and "$ 1.500,00" in dialogo.label_resumen.text()
    assert not dialogo.boton_registrar.isEnabled()
    dialogo.tabla.selectRow(0)
    assert not dialogo.boton_editar.isEnabled()

    admin = DialogoBitacoraMovil(movil_id, puede_registrar=True, puede_editar=True)
    admin.tabla.selectRow(0)
    assert admin.boton_editar.isEnabled() and admin.boton_eliminar.isEnabled()

    formulario = DialogoIntervencion("Rojo 18", bitacora_movil.listar(movil_id)[0])
    datos = formulario.datos()
    assert (datos.tipo, datos.descripcion, datos.costo, datos.kilometraje) == ("Preventivo", "Engrase", 1500.0, None)


def test_permisos_no_apagan_el_boton_bitacora(qapp):
    from PySide6.QtWidgets import QPushButton, QWidget

    celda, protegidas = QWidget(), QWidget()
    bitacora = QPushButton("🔧 Bitácora", celda)
    protegidas.setParent(celda)
    celda.acciones_protegidas = protegidas
    ventana = SimpleNamespace(_permisos=SimpleNamespace(editar_padron=False))
    MainWindow._aplicar_permiso_acciones(ventana, celda)
    assert not protegidas.isEnabled() and bitacora.isEnabled()

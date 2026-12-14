"""QR propio de los cajones (A1-S01) y apertura de cilindros ERA por N° de serie:
normalización, catálogo del generador, resolución del código y filtro del Inventario.
La parte de la base está en supabase/tests/qr_propio_sububicaciones_era.sql."""

from unittest import mock

import pytest
from PySide6.QtWidgets import QApplication

from app.services import qr_service
from app.services.inventario_service import Sububicacion, Ubicacion, item_desde_fila, sububicacion_desde_fila
from app.services.mantenimiento_service import FichaActivo, MantenimientoCliente, MantenimientoError
from app.services.supabase_client import SupabaseCredenciales

pytestmark = pytest.mark.rapido


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.mark.parametrize("texto, esperado", [
    ("a1-s01", "A1-S01"),                                   # cajón
    ("https://x.io/movil/?c=A1-S03", "A1-S03"),
    ("MSA 778/12", "MSA77812"),                              # N° de serie tipeado
    ("msa-778-12", "MSA-778-12"),
    ("A1'07", "A1-07"),                                      # pistola en teclado US
    ("", None), ("¡¡", None),
])
def test_codigo_o_serie(texto, esperado):
    assert qr_service.codigo_o_serie(texto) == esperado


def test_clave_serie_igual_que_la_base():
    assert qr_service.clave_serie(" msa-778/12 ") == qr_service.clave_serie("MSA77812") == "MSA77812"


def test_sububicacion_lee_su_codigo_y_el_generador_lo_usa():
    sub = sububicacion_desde_fila({"id": "s1", "ubicacion_id": "u1", "nombre": "Cajón 5", "codigo": "A1-S01"})
    viejo = sububicacion_desde_fila({"id": "s2", "ubicacion_id": "u1", "nombre": "Techo"})   # base sin migrar
    assert sub.codigo == "A1-S01" and viejo.codigo is None
    u = Ubicacion(id="u1", codigo="A1", nombre="Autobomba 1", tipo="MOVIL", frecuencia_control="SEMANAL",
                  orden=1, activo=True)
    elementos = qr_service.elementos_qr([u], [sub, viejo])
    cajones = {e.titulo: e.codigo for e in elementos if e.tipo == qr_service.TIPO_SUBUBICACION}
    assert cajones == {"Cajón 5": "A1-S01", "Techo": "A1"}


# -- Resolución del código en el escritorio ------------------------------------------------

def _cliente(*respuestas):
    session = mock.Mock()
    session.headers = {}
    lista = []
    for r in respuestas:
        resp = mock.Mock(status_code=200, content=b"x")
        resp.json.return_value = r
        resp.raise_for_status.return_value = None
        lista.append(resp)
    session.request.side_effect = lista
    return MantenimientoCliente(SupabaseCredenciales("https://x.supabase.co", "k"), session=session), session


def test_resuelve_item_cajon_ubicacion_y_serie():
    cliente, session = _cliente([{"codigo_qr": "A1-07", "nombre": "Hacha"}])
    r = cliente.resolver_codigo("A1-07")
    assert r.tipo == "ITEM" and r.item_codigo == "A1-07" and not r.es_lugar

    cliente, session = _cliente([], [{"id": "s1", "ubicacion_id": "u1", "nombre": "Cajón 5", "codigo": "A1-S01",
                                      "activo": True}])
    r = cliente.resolver_codigo("A1-S01")
    assert (r.tipo, r.ubicacion_id, r.sububicacion_id, r.titulo) == ("SUBUBICACION", "u1", "s1", "Cajón 5")
    assert r.es_lugar
    assert session.request.call_args_list[1].kwargs["params"]["codigo"] == "eq.A1-S01"

    cliente, _ = _cliente([], [], [{"id": "u9", "codigo": "DEP", "nombre": "Depósito"}])
    r = cliente.resolver_codigo("DEP")
    assert r.tipo == "UBICACION" and r.ubicacion_id == "u9" and r.sububicacion_id is None

    cilindros = [{"codigo_qr": "DEP-03", "numero_serie": "MSA 778/12", "nombre": "Cilindro", "activo": True}]
    cliente, _ = _cliente([], [], [], cilindros)
    r = cliente.resolver_codigo("MSA77812")
    assert r.tipo == "ERA" and r.item_codigo == "DEP-03"

    cliente, _ = _cliente([], [], [], [])
    with pytest.raises(MantenimientoError, match="ni cilindro"):
        cliente.resolver_codigo("NADA-1")


def test_cajon_dado_de_baja_y_base_sin_migrar():
    cliente, _ = _cliente([], [{"id": "s1", "ubicacion_id": "u1", "nombre": "Roto", "codigo": "A1-S02",
                                "activo": False}])
    with pytest.raises(MantenimientoError, match="dado de baja"):
        cliente.resolver_codigo("A1-S02")
    # Sin la columna `codigo` (400): se saltea y sigue buscando.
    session = mock.Mock()
    session.headers = {}
    ok = mock.Mock(status_code=200, content=b"x")
    ok.json.return_value = []
    ok.raise_for_status.return_value = None
    error = mock.Mock(status_code=400, content=b"x", text="column codigo does not exist")
    error.json.return_value = {"message": "column inventario_sububicaciones.codigo does not exist"}
    error.raise_for_status.side_effect = Exception("400")
    ubic = mock.Mock(status_code=200, content=b"x")
    ubic.json.return_value = [{"id": "u1", "codigo": "A1", "nombre": "Autobomba 1"}]
    ubic.raise_for_status.return_value = None
    session.request.side_effect = [ok, error, ubic]
    cliente = MantenimientoCliente(SupabaseCredenciales("https://x.supabase.co", "k"), session=session)
    assert cliente.resolver_codigo("A1").tipo == "UBICACION"


def test_resolver_y_cargar_abre_ficha_o_lugar():
    from app.services.mantenimiento_service import ResolucionQr
    from app.ui.mantenimiento_view import resolver_y_cargar

    ficha = mock.Mock(spec=FichaActivo)
    cliente = mock.Mock()
    cliente.resolver_codigo.return_value = ResolucionQr("ERA", "MSA77812", item_codigo="DEP-03")
    cliente.ficha_por_codigo.return_value = ficha
    assert resolver_y_cargar(cliente, "MSA77812") is ficha
    cliente.ficha_por_codigo.assert_called_once_with("DEP-03")

    lugar = ResolucionQr("SUBUBICACION", "A1-S01", ubicacion_id="u1", sububicacion_id="s1", titulo="Cajón 5")
    cliente.resolver_codigo.return_value = lugar
    assert resolver_y_cargar(cliente, "A1-S01") is lugar

    viejo = mock.Mock(spec=["ficha_por_codigo"])                  # cliente sin resolver (pruebas viejas)
    viejo.ficha_por_codigo.return_value = ficha
    assert resolver_y_cargar(viejo, "A1-07") is ficha


def test_inventario_muestra_solo_el_cajon_escaneado(app):
    from app.ui.inventario_view import PaginaInventario

    def item(iid, codigo, sub):
        return item_desde_fila({"id": iid, "codigo_qr": codigo, "nombre": codigo, "categoria": "HERRAMIENTA",
                                "ubicacion": "A1", "estado": "OPERATIVO", "activo": True, "ubicacion_id": "u1",
                                "sububicacion_id": sub})

    class _Falso:
        def listar(self, incluir_bajas=False):
            return []

    pagina = PaginaInventario(cliente_factory=_Falso)
    pagina._al_cargar([item("i1", "A1-01", "s1"), item("i2", "A1-02", "s2"), item("i3", "A1-03", None)])
    pagina.mostrar_lugar("u1", "s1", "Cajón A1-S01 · Cajón 5")
    assert [i.codigo_qr for i in pagina.items_visibles()] == ["A1-01"]
    assert not pagina.boton_filtro_lugar.isHidden() and "A1-S01" in pagina.boton_filtro_lugar.text()
    pagina.mostrar_lugar("u1", None, "Ubicación A1")
    assert len(pagina.items_visibles()) == 3
    pagina.quitar_filtro_lugar()
    assert len(pagina.items_visibles()) == 3 and pagina.boton_filtro_lugar.isHidden()

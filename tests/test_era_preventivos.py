"""Servicios de la jerarquía de inventario, cilindros ERA, preventivos y semáforos."""

from unittest import mock

import pytest

from app.services import era_service as es
from app.services import mantenimiento_service as ms
from app.services.inventario_service import EventoAuditoria, InventarioCliente, InventarioError
from app.services.supabase_client import SupabaseCredenciales


def _sesion(*respuestas):
    session = mock.Mock()
    session.headers = {}
    resps = []
    for r in respuestas:
        resp = mock.Mock(status_code=200, content=b"x")
        resp.json.return_value = r
        resp.raise_for_status.return_value = None
        resps.append(resp)
    session.request.side_effect = resps
    return session


CRED = SupabaseCredenciales("https://x.supabase.co", "k")


# -- Semáforo (mismos umbrales que fs_estado_por_dias) --------------------------------

@pytest.mark.parametrize("frecuencia, dias, esperado", [
    ("SEMANAL", 0, "VERDE"), ("SEMANAL", 4, "VERDE"), ("SEMANAL", 5, "AMARILLO"), ("SEMANAL", 7, "AMARILLO"),
    ("SEMANAL", 8, "ROJO"),
    ("MENSUAL", 24, "VERDE"), ("MENSUAL", 25, "AMARILLO"), ("MENSUAL", 29, "AMARILLO"), ("MENSUAL", 30, "ROJO"),
    ("DIARIA", 0, "VERDE"), ("DIARIA", 1, "AMARILLO"), ("DIARIA", 2, "ROJO"),
])
def test_semaforo_por_dias(frecuencia, dias, esperado):
    assert ms.semaforo_por_dias(frecuencia, dias) == esperado


def test_estado_por_dias_nunca_hecha_y_umbrales_propios():
    assert ms.estado_por_dias("SEMANAL", 0, nunca_hecha=True) == "PENDIENTE"
    assert ms.estado_por_dias("SEMANAL", 9, nunca_hecha=True) == "VENCIDA"
    assert ms.semaforo_por_dias("SEMANAL", 6, {"SEMANAL": (3, 6)}) == "ROJO"
    assert ms.semaforo_de_estado("FALLA") == "ROJO"


def test_tarea_item_trae_semaforo_de_la_vista_o_lo_deriva():
    base = {"tarea_id": "t", "frecuencia": "SEMANAL", "titulo": "Bomba", "estado_tarea": "POR_VENCER"}
    assert ms.tarea_item_desde_fila(base).semaforo == "AMARILLO"
    assert ms.tarea_item_desde_fila({**base, "semaforo": "ROJO", "dias_transcurridos": 9}).dias_transcurridos == 9


# -- Preventivos y lecturas -------------------------------------------------------------

def test_lectura_firmada_y_correccion_solo_admin():
    session = _sesion({"ok": True, "lectura_id": "L1", "huella": "ab" * 32, "anterior": 1000})
    cliente = ms.MantenimientoCliente(CRED, session=session)
    r = cliente.registrar_lectura(5, "i1", "ODOMETRO_KM", 1250.5)
    assert r.id == "L1" and r.huella and r.extra["anterior"] == 1000
    cuerpo = session.request.call_args.kwargs["json"]
    assert cuerpo["p_medidor"] == "ODOMETRO_KM" and cuerpo["p_cliente_id"] and cuerpo["p_fecha_hora"]
    assert cuerpo["p_correccion"] is False
    with pytest.raises(ms.MantenimientoError):
        cliente.registrar_lectura(5, "i1", "ODOMETRO_KM", 900, correccion=True, motivo_correccion="x",
                                  rol="BOMBERO")
    with pytest.raises(ms.MantenimientoError, match="motivo"):
        cliente.registrar_lectura(5, "i1", "ODOMETRO_KM", 900, correccion=True, rol="ADMIN")
    with pytest.raises(ms.MantenimientoError):
        cliente.registrar_lectura(5, "i1", "LITROS", 1)
    assert session.request.call_count == 1


def test_lectura_menor_se_traduce():
    cliente = ms.MantenimientoCliente(CRED, session=_sesion({"ok": False, "motivo": "LECTURA_MENOR_A_LA_ANTERIOR"}))
    with pytest.raises(ms.MantenimientoError, match="menor que la anterior"):
        cliente.registrar_lectura(5, "i1", "HORAS_BOMBA", 10)


def test_preventivo_item_describe_intervalo_y_vencimiento():
    p = ms.preventivo_item_desde_fila({
        "item_id": "i1", "preventivo_id": "p1", "titulo": "Service motor", "medidor": "ODOMETRO_KM",
        "intervalo": 10000, "aviso_antes": 1000, "intervalo_dias": 365, "aviso_dias": 30, "critica": False,
        "lectura_actual": 19500, "ultima_fecha": "2026-06-01T12:00:00+00:00", "ultimo_valor": 10000,
        "proximo_valor": 20000, "restante": 500, "dias_restantes": 180, "estado": "POR_VENCER",
        "semaforo": "AMARILLO"})
    assert p.describir_intervalo() == "cada 10.000 km o cada 365 días (lo que ocurra primero)"
    assert p.describir_vencimiento() == "faltan 500 km · faltan 180 días"
    nuevo = ms.preventivo_item_desde_fila({"item_id": "i1", "preventivo_id": "p2", "titulo": "Bomba",
                                           "medidor": "HORAS_BOMBA", "intervalo": 100, "estado": "PENDIENTE"})
    assert "punto de partida" in nuevo.describir_vencimiento() and nuevo.semaforo == "AMARILLO"


def test_guardar_preventivo_y_frecuencia_exigen_admin():
    session = _sesion()
    cliente = ms.MantenimientoCliente(CRED, session=session)
    with pytest.raises(ms.MantenimientoError):
        cliente.guardar_preventivo(5, "JEFATURA", {"titulo": "x"})
    with pytest.raises(ms.MantenimientoError):
        cliente.guardar_frecuencia(5, "ADMIN", "SEMANAL", 8, 5)     # amarillo después del rojo
    session.request.assert_not_called()


# -- Cilindros ERA ------------------------------------------------------------------------

@pytest.mark.parametrize("inicial, final, nominal, resultado, error", [
    (300, 2216, 2216, "COMPLETA", None),
    (300, 2000, 2216, "COMPLETA", None),          # 90,3 %
    (300, 1900, 2216, "PARCIAL", None),
    (300, 2437.6, 2216, "COMPLETA", None),        # 110 % exacto: permitido
    (300, 2438, 2216, None, "2.437,6 PSI"),
    (300, 2440, 2216, None, "110 %"),
    (2000, 1500, 2216, None, "menor que la inicial"),
    (50, 300, 300, "COMPLETA", None),             # tubo de 300 bar
    (None, 300, 300, None, "no son válidas"),
])
def test_prever_recarga(inicial, final, nominal, resultado, error):
    prev = es.prever_recarga(inicial, final, nominal)
    assert prev.resultado == resultado
    assert (error is None and prev.error is None) or (error and error in prev.error)


def _fila_cilindro(**kw):
    base = {"item_id": "c1", "codigo_qr": "A1-07", "nombre": "Cilindro ERA 123", "numero_serie": "SN123",
            "estado": "OPERATIVO", "activo": True, "presion_nominal": 2216, "unidad_presion": "PSI",
            "estado_prueba": "VIGENTE", "vida_util_vencida": False, "recargas": 3}
    base.update(kw)
    return base


@pytest.mark.parametrize("cambios, fragmento", [
    ({"estado_prueba": "VENCIDA"}, "prueba hidráulica"),
    ({"vida_util_vencida": True}, "vida útil"),
    ({"estado": "EN_REPARACION"}, "OPERATIVO"),
    ({}, None),
])
def test_bloqueos_de_recarga(cambios, fragmento):
    bloqueo = es.cilindro_desde_fila(_fila_cilindro(**cambios)).bloqueo_recarga
    assert (fragmento is None and bloqueo is None) or (fragmento and fragmento in bloqueo)


def test_registrar_recarga_firmada():
    session = _sesion({"ok": True, "recarga_id": "r1", "resultado": "COMPLETA", "porcentaje_carga": 99.5,
                       "huella": "f" * 64, "avisos": ["PRUEBA_HIDRAULICA_POR_VENCER"]})
    cliente = es.EraCliente(CRED, session=session)
    cil = es.cilindro_desde_fila(_fila_cilindro())
    r = cliente.registrar_recarga(9, cil.item_id, 300, 2205, compresor=" Bauer ", cilindro=cil)
    assert r.resultado == "COMPLETA" and r.huella and "vence" in r.avisos[0]
    cuerpo = session.request.call_args.kwargs["json"]
    assert session.request.call_args.args[1].endswith("/rpc/rpc_era_recarga_registrar")
    assert cuerpo["p_compresor"] == "Bauer" and cuerpo["p_cliente_id"] and cuerpo["p_fecha_hora"]


def test_recarga_bloqueada_no_sale_a_la_red():
    session = _sesion()
    cliente = es.EraCliente(CRED, session=session)
    with pytest.raises(es.EraError, match="VENCIDA"):
        cliente.registrar_recarga(9, "c1", 300, 2200, cilindro=es.cilindro_desde_fila(
            _fila_cilindro(estado_prueba="VENCIDA")))
    with pytest.raises(es.EraError, match="110"):
        cliente.registrar_recarga(9, "c1", 300, 3000, cilindro=es.cilindro_desde_fila(_fila_cilindro()))
    with pytest.raises(es.EraError):
        cliente.registrar_recarga(None, "c1", 300, 2200)
    session.request.assert_not_called()


def test_guardar_cilindro_valida_y_exige_admin():
    session = _sesion({"ok": True, "item": {"id": "c9", "codigo_qr": "A1-08", "nombre": "Cilindro ERA X1",
                                            "numero_serie": "X1", "activo": True, "estado": "OPERATIVO"},
                       "cilindro": {"item_id": "c9", "presion_nominal": 300, "unidad_presion": "BAR"}})
    cliente = es.EraCliente(CRED, session=session)
    with pytest.raises(es.EraError):
        cliente.guardar_cilindro(1, "BOMBERO", {"numero_serie": "X1", "ubicacion_id": "u"})
    with pytest.raises(es.EraError, match="serie"):
        cliente.guardar_cilindro(1, "ADMIN", {"ubicacion_id": "u"})
    with pytest.raises(es.EraError, match="fuera de rango"):
        cliente.guardar_cilindro(1, "ADMIN", {"numero_serie": "X1", "ubicacion_id": "u", "unidad_presion": "BAR",
                                              "presion_nominal": 2216})
    cil = cliente.guardar_cilindro(1, "ADMIN", {"numero_serie": " x1 ", "ubicacion_id": "u", "unidad_presion": "BAR",
                                                "presion_nominal": 300, "observaciones": ""})
    assert cil.codigo_qr == "A1-08" and cil.nominal_legible == "300 bar"
    datos = session.request.call_args.kwargs["json"]["p_datos"]
    assert datos == {"numero_serie": "x1", "ubicacion_id": "u", "unidad_presion": "BAR", "presion_nominal": 300}


def test_buscar_por_codigo_o_serie():
    session = _sesion([], [_fila_cilindro()])
    cil = es.EraCliente(CRED, session=session).buscar(" sn123 ")
    assert cil.numero_serie == "SN123"
    assert session.request.call_args.kwargs["params"]["numero_serie"] == "eq.SN123"


# -- Jerarquía de inventario ------------------------------------------------------------------

def test_jerarquia_y_abm_de_ubicaciones():
    session = _sesion(
        [{"id": "u1", "codigo": "A1", "nombre": "Autobomba 1", "tipo": "MOVIL", "frecuencia_control": "SEMANAL",
          "orden": 1, "activo": True, "vehiculo_item_id": "v1", "items_activos": 22, "sububicaciones_activas": 5}],
        [{"id": "s1", "ubicacion_id": "u1", "nombre": "Cajón N° 5", "orden": 5, "activo": True}],
        [{"id": "v1", "codigo_qr": "A1", "nombre": "Autobomba 1", "categoria": "VEHICULO", "ubicacion": "Autobomba 1",
          "estado": "OPERATIVO", "activo": True, "fecha_alta": "2026-12-01T10:00:00+00:00",
          "updated_at": "2026-12-01T10:00:00+00:00", "numero_correlativo": 0, "ubicacion_id": "u1"}],
    )
    j = InventarioCliente(CRED, session=session).jerarquia()
    assert j.ubicaciones[0].es_movil and j.ubicaciones[0].etiqueta == "A1 · Autobomba 1"
    assert [s.nombre for s in j.subs_de("u1")] == ["Cajón N° 5"]
    assert j.items[0].es_vehiculo_de_movil


def test_abm_ubicacion_exige_admin_y_traduce_motivos():
    session = _sesion({"ok": False, "motivo": "TIENE_ITEMS_ACTIVOS"})
    cliente = InventarioCliente(CRED, session=session)
    with pytest.raises(InventarioError):
        cliente.guardar_ubicacion(3, "BOMBERO", {"codigo": "A1"})
    with pytest.raises(InventarioError, match="ítems o sub-ubicaciones"):
        cliente.baja_ubicacion(3, "ADMIN", "u1", "Unidad vendida")
    assert session.request.call_count == 1


def test_resumen_de_auditoria():
    ev = EventoAuditoria(1, "inventario_cuartel", "i1", "MODIFICACION", None, "Ana", "59-1", {
        "ubicacion": {"antes": "Autobomba 1 › Cajón 5", "despues": "Autobomba 2"},
        "ubicacion_id": {"antes": "u1", "despues": "u2"}, "cantidad": {"antes": 1, "despues": 3}}, None)
    assert ev.resumen() == "Cantidad: 1 → 3 · Ubicación: Autobomba 1 › Cajón 5 → Autobomba 2"

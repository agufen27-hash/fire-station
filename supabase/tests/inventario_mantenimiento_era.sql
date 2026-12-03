-- Pruebas de las migraciones 20261203131607 / 132057 / 132148 (inventario jerárquico,
-- semáforos, preventivos, control de inventario, ERA y acceso móvil).
-- Corren en PGlite con tools/pglite_migraciones/run.mjs (ver ese archivo).
-- Cada bloque "-- @@ nombre" es una prueba; el estado se acumula en orden.

-- @@ preparación: personal de prueba
insert into public.personal_cloud (id, legajo, nombre_completo, rol, activo) values
  (1, 'A100', 'PEREZ, ANA', 'ADMIN', true),
  (2, '200', 'GOMEZ, LUIS', 'BOMBERO', true),
  (3, '300', 'DIAZ, EVA', 'BOMBERO', false);
create or replace function pg_temp.ok(r jsonb) returns jsonb language plpgsql as $$
begin
  if not coalesce((r->>'ok')::boolean, false) then raise exception 'se esperaba ok y vino %', r; end if;
  return r;
end $$;
create or replace function pg_temp.motivo(r jsonb, esperado text) returns void language plpgsql as $$
begin
  if coalesce(r->>'motivo', '') <> esperado then raise exception 'se esperaba % y vino %', esperado, r; end if;
end $$;

-- @@ inventario: un bombero no puede crear ubicaciones
select pg_temp.motivo(public.rpc_inventario_ubicacion_guardar(2, null, '{"codigo":"A1","nombre":"Autobomba 1"}'), 'OPERADOR_NO_ADMIN');

-- @@ inventario: crear un móvil crea su activo VEHICULO con el código de la ubicación
do $$
declare r jsonb; v record;
begin
  r := pg_temp.ok(public.rpc_inventario_ubicacion_guardar(1, null,
         '{"codigo":"a1","nombre":"Autobomba 1","vehiculo":{"marca_modelo":"Mercedes 1517","numero_serie":"AB123CD"}}'));
  select * into v from public.inventario_cuartel where codigo_qr = 'A1';
  assert v.categoria = 'VEHICULO' and v.numero_correlativo = 0 and v.marca_modelo = 'Mercedes 1517', 'vehículo mal creado';
  assert v.ubicacion = 'Autobomba 1', 'texto de ubicación: ' || v.ubicacion;
  perform pg_temp.ok(public.rpc_inventario_ubicacion_guardar(1, null, '{"codigo":"A2","nombre":"Autobomba 2"}'));
  perform pg_temp.ok(public.rpc_inventario_ubicacion_guardar(1, null, '{"codigo":"DEP","nombre":"Depósito","tipo":"DEPOSITO"}'));
  assert not exists (select 1 from public.inventario_cuartel where codigo_qr = 'DEP'), 'un depósito no tiene vehículo';
end $$;

-- @@ inventario: sub-ubicaciones y numeración correlativa A1-01, A1-02...
do $$
declare u uuid; s5 uuid; st uuid; r jsonb;
begin
  select id into u from public.inventario_ubicaciones where codigo = 'A1';
  s5 := (pg_temp.ok(public.rpc_inventario_sububicacion_guardar(1, null,
           jsonb_build_object('ubicacion_id', u, 'nombre', 'Cajón N° 5', 'orden', 5)))->'sububicacion'->>'id')::uuid;
  st := (pg_temp.ok(public.rpc_inventario_sububicacion_guardar(1, null,
           jsonb_build_object('ubicacion_id', u, 'nombre', 'Bolso de Trauma', 'orden', 9)))->'sububicacion'->>'id')::uuid;
  perform pg_temp.motivo(public.rpc_inventario_sububicacion_guardar(1, null,
           jsonb_build_object('ubicacion_id', u, 'nombre', 'cajón n° 5')), 'SUBUBICACION_DUPLICADA');
  r := pg_temp.ok(public.rpc_inventario_guardar(1, null, jsonb_build_object(
         'nombre', 'Hacha', 'categoria', 'HERRAMIENTA', 'sububicacion_id', s5, 'numero_serie', 'H-1')));
  assert r->'item'->>'codigo_qr' = 'A1-01', 'primer correlativo: ' || (r->'item'->>'codigo_qr');
  assert r->'item'->>'ubicacion' = 'Autobomba 1 › Cajón N° 5', 'texto: ' || (r->'item'->>'ubicacion');
  r := pg_temp.ok(public.rpc_inventario_guardar(1, null, jsonb_build_object(
         'nombre', 'Collar cervical', 'categoria', 'MEDICO', 'sububicacion_id', st, 'cantidad', 3)));
  assert r->'item'->>'codigo_qr' = 'A1-02';
  r := pg_temp.ok(public.rpc_inventario_guardar(1, null, jsonb_build_object(
         'nombre', 'Linterna', 'categoria', 'OTRO', 'ubicacion_id', u)));
  assert r->'item'->>'codigo_qr' = 'A1-03';
end $$;

-- @@ inventario: un número dado de baja no se reutiliza
do $$
declare r jsonb; u uuid;
begin
  select id into u from public.inventario_ubicaciones where codigo = 'A1';
  perform pg_temp.ok(public.rpc_inventario_baja(1, (select id from public.inventario_cuartel where codigo_qr = 'A1-03'), 'Rota'));
  r := pg_temp.ok(public.rpc_inventario_guardar(1, null, jsonb_build_object(
         'nombre', 'Linterna nueva', 'categoria', 'OTRO', 'ubicacion_id', u)));
  assert r->'item'->>'codigo_qr' = 'A1-04', 'tras la baja: ' || (r->'item'->>'codigo_qr');
end $$;

-- @@ inventario: sub-ubicación de otra ubicación rechazada; bombero no edita ítems
do $$
declare u2 uuid; s uuid;
begin
  select id into u2 from public.inventario_ubicaciones where codigo = 'A2';
  select id into s from public.inventario_sububicaciones where nombre = 'Cajón N° 5';
  perform pg_temp.motivo(public.rpc_inventario_guardar(1, null, jsonb_build_object(
    'nombre', 'X', 'categoria', 'OTRO', 'ubicacion_id', u2, 'sububicacion_id', s)), 'SUBUBICACION_INEXISTENTE');
  perform pg_temp.motivo(public.rpc_inventario_guardar(2, null, jsonb_build_object(
    'nombre', 'X', 'categoria', 'OTRO', 'ubicacion_id', u2)), 'OPERADOR_NO_ADMIN');
end $$;

-- @@ inventario: renombrar una sub-ubicación actualiza el texto de sus ítems
do $$
declare s uuid;
begin
  select id into s from public.inventario_sububicaciones where nombre = 'Cajón N° 5';
  perform pg_temp.ok(public.rpc_inventario_sububicacion_guardar(1, s, '{"nombre":"Cajón 5 (izq.)"}'));
  assert (select ubicacion from public.inventario_cuartel where codigo_qr = 'A1-01') = 'Autobomba 1 › Cajón 5 (izq.)';
end $$;

-- @@ inventario: mover renumera; conservar_codigo mantiene la etiqueta
do $$
declare u2 uuid; r jsonb; i1 uuid; i4 uuid;
begin
  select id into u2 from public.inventario_ubicaciones where codigo = 'A2';
  select id into i1 from public.inventario_cuartel where codigo_qr = 'A1-01';
  select id into i4 from public.inventario_cuartel where codigo_qr = 'A1-04';
  r := pg_temp.ok(public.rpc_inventario_guardar(1, i4, jsonb_build_object(
         'nombre', 'Linterna nueva', 'categoria', 'OTRO', 'ubicacion_id', u2)));
  assert r->'item'->>'codigo_qr' = 'A2-01', 'renumerado: ' || (r->'item'->>'codigo_qr');
  r := pg_temp.ok(public.rpc_inventario_guardar(1, i4, jsonb_build_object(
         'nombre', 'Linterna nueva', 'categoria', 'OTRO', 'ubicacion_id', (select id from public.inventario_ubicaciones where codigo='A1'),
         'conservar_codigo', true)));
  assert r->'item'->>'codigo_qr' = 'A2-01' and r->'item'->>'numero_correlativo' is null, 'conservar: ' || r::text;
  perform pg_temp.motivo(public.rpc_inventario_guardar(1, (select id from public.inventario_cuartel where codigo_qr='A1'),
          jsonb_build_object('nombre', 'Autobomba 1', 'categoria', 'VEHICULO', 'ubicacion_id', u2)), 'VEHICULO_NO_SE_MUEVE');
end $$;

-- @@ inventario: reglas de baja y de código de ubicación
do $$
declare u uuid;
begin
  select id into u from public.inventario_ubicaciones where codigo = 'A1';
  perform pg_temp.motivo(public.rpc_inventario_ubicacion_baja(1, u, 'x'), 'TIENE_ITEMS_ACTIVOS');
  perform pg_temp.motivo(public.rpc_inventario_ubicacion_guardar(1, u, '{"codigo":"Z9","nombre":"Autobomba 1"}'), 'CODIGO_EN_USO');
  perform pg_temp.motivo(public.rpc_inventario_baja(1, (select id from public.inventario_cuartel where codigo_qr='A1'), 'x'),
                         'VEHICULO_BAJA_CON_UBICACION');
  perform pg_temp.motivo(public.rpc_inventario_baja(1, (select id from public.inventario_cuartel where codigo_qr='A1-01'), ' '),
                         'FALTA_MOTIVO_BAJA');
end $$;

-- @@ auditoría: registra operador y cambios; es inmutable; el inventario no se borra
do $$
declare n integer; ok boolean;
begin
  select count(*) into n from public.inventario_auditoria a
   where a.registro_id = (select id from public.inventario_cuartel where codigo_qr = 'A2-01');
  assert n >= 3, 'eventos de A2-01: ' || n;
  assert exists (select 1 from public.inventario_auditoria where operacion = 'BAJA' and operador_id = 1), 'baja auditada';
  assert exists (select 1 from public.inventario_auditoria where cambios ? 'codigo_qr'
                   and cambios->'codigo_qr'->>'antes' = 'A1-04' and cambios->'codigo_qr'->>'despues' = 'A2-01'),
         'cambio de código auditado';
  begin update public.inventario_auditoria set operador_id = 2; ok := false;
  exception when insufficient_privilege then ok := true; end;
  assert ok, 'la auditoría se pudo modificar';
  begin delete from public.inventario_cuartel where codigo_qr = 'A1-01'; ok := false;
  exception when insufficient_privilege then ok := true; end;
  assert ok, 'se pudo borrar un ítem';
  assert (public.fs_verificar_huella('AUDITORIA', (select max(id)::text from public.inventario_auditoria))->>'integro')::boolean;
end $$;

-- @@ semáforos: umbrales exactos (semanal 5-7 amarillo, >7 rojo; mensual 25-30 amarillo, >=30 rojo)
do $$
begin
  assert public.fs_estado_por_dias('SEMANAL', 4, false) = 'AL_DIA';
  assert public.fs_estado_por_dias('SEMANAL', 5, false) = 'POR_VENCER';
  assert public.fs_estado_por_dias('SEMANAL', 7, false) = 'POR_VENCER';
  assert public.fs_estado_por_dias('SEMANAL', 8, false) = 'VENCIDA';
  assert public.fs_estado_por_dias('MENSUAL', 24, false) = 'AL_DIA';
  assert public.fs_estado_por_dias('MENSUAL', 25, false) = 'POR_VENCER';
  assert public.fs_estado_por_dias('MENSUAL', 29, false) = 'POR_VENCER';
  assert public.fs_estado_por_dias('MENSUAL', 30, false) = 'VENCIDA';
  assert public.fs_estado_por_dias('SEMANAL', 0, true) = 'PENDIENTE';
  assert public.fs_semaforo('PENDIENTE') = 'AMARILLO' and public.fs_semaforo('FALLA') = 'ROJO';
end $$;

-- @@ semáforos: la vista de tareas cuenta días de calendario y el motor saca de servicio
do $$
declare v uuid; reg uuid; d integer; s text; e jsonb;
begin
  select id into v from public.inventario_cuartel where codigo_qr = 'A1';
  foreach d in array array[8, 7, 5, 4] loop
    insert into public.mantenimiento_registros (item_id, frecuencia, responsable_id, resultado, fecha_hora)
    values (v, 'SEMANAL', 2, 'APROBADO', now() - make_interval(days => d)) returning id into reg;
    insert into public.mantenimiento_registro_tareas (registro_id, tarea_id, titulo, critica, estado)
    select reg, tarea_id, titulo, critica, 'OK' from public.vw_mantenimiento_tareas_item
     where item_id = v and frecuencia = 'SEMANAL';
    select string_agg(distinct semaforo, ',') into s from public.vw_mantenimiento_tareas_item
     where item_id = v and frecuencia = 'SEMANAL';
    assert s = case d when 8 then 'ROJO' when 4 then 'VERDE' else 'AMARILLO' end, format('día %s: %s', d, s);
    if d = 8 then
      e := public.mantenimiento_aplicar_estado(v);
      assert e->>'estado_nuevo' = 'FUERA_DE_SERVICIO', 'crítica semanal vencida: ' || e::text;
    end if;
  end loop;
  e := public.mantenimiento_aplicar_estado(v);
  assert e->>'estado_nuevo' = 'OPERATIVO', 'regularizado: ' || e::text;
end $$;

-- @@ checklist desde el celular: firma, huella, idempotencia, inmutabilidad
do $$
declare v uuid; r jsonb; r2 jsonb; cid uuid := gen_random_uuid(); reg record; ok boolean;
begin
  select id into v from public.inventario_cuartel where codigo_qr = 'A1';
  r := pg_temp.ok(public.rpc_mantenimiento_registrar(2, v, 'DIARIA',
         (select jsonb_agg(jsonb_build_object('tarea_id', tarea_id, 'estado', 'OK'))
            from public.vw_mantenimiento_tareas_item where item_id = v and frecuencia = 'DIARIA'),
         'Todo bien', null, cid, 'MOVIL', '{"metodo":"LEGAJO_PIN","ip":"10.0.0.5","dispositivo":"Android"}'));
  select * into reg from public.mantenimiento_registros where id = (r->>'registro_id')::uuid;
  assert reg.origen = 'MOVIL' and reg.firma_metodo = 'LEGAJO_PIN' and reg.firma_legajo = '200'
         and reg.firma_nombre is not null and reg.registrado_at is not null and reg.huella = r->>'huella', 'firma: ' || to_jsonb(reg)::text;
  assert (public.fs_verificar_huella('CHECKLIST', reg.id::text)->>'integro')::boolean, 'huella del checklist';
  r2 := pg_temp.ok(public.rpc_mantenimiento_registrar(2, v, 'DIARIA', '[]', '', null, cid, 'MOVIL', null));
  assert (r2->>'ya_aplicado')::boolean and r2->>'registro_id' = r->>'registro_id', 'idempotencia';
  begin update public.mantenimiento_registros set resultado = 'FALLIDO' where id = reg.id; ok := false;
  exception when insufficient_privilege then ok := true; end;
  assert ok, 'el checklist se pudo modificar';
  begin delete from public.mantenimiento_registro_tareas where registro_id = reg.id; ok := false;
  exception when insufficient_privilege then ok := true; end;
  assert ok, 'el detalle del checklist se pudo borrar';
end $$;

-- @@ lecturas: no bajan salvo corrección de un ADMIN con motivo
do $$
declare v uuid; r jsonb;
begin
  select id into v from public.inventario_cuartel where codigo_qr = 'A1';
  perform pg_temp.ok(public.rpc_mantenimiento_lectura_registrar(2, v, 'ODOMETRO_KM', 1000));
  perform pg_temp.motivo(public.rpc_mantenimiento_lectura_registrar(2, v, 'ODOMETRO_KM', 900), 'LECTURA_MENOR_A_LA_ANTERIOR');
  perform pg_temp.motivo(public.rpc_mantenimiento_lectura_registrar(2, v, 'ODOMETRO_KM', 950, null, null, 'MOVIL', null, true, 'error'),
                         'CORRECCION_SOLO_ADMIN');
  perform pg_temp.motivo(public.rpc_mantenimiento_lectura_registrar(1, v, 'ODOMETRO_KM', 950, null, null, 'ESCRITORIO', null, true, ''),
                         'FALTA_MOTIVO_CORRECCION');
  r := pg_temp.ok(public.rpc_mantenimiento_lectura_registrar(1, v, 'ODOMETRO_KM', 950, null, null, 'ESCRITORIO', null, true,
                                                             'Se tipeó mal el odómetro'));
  assert (select es_correccion from public.mantenimiento_lecturas where id = (r->>'lectura_id')::uuid), 'corrección marcada';
  assert (select valor from public.vw_mantenimiento_lecturas_actuales where item_id = v and medidor = 'ODOMETRO_KM') = 950;
  assert (public.fs_verificar_huella('LECTURA', r->>'lectura_id')->>'integro')::boolean, 'huella de lectura';
end $$;

-- @@ preventivos: pendiente -> al día -> por vencer -> vencido por km
do $$
declare v uuid; p uuid; est text;
begin
  select id into v from public.inventario_cuartel where codigo_qr = 'A1';
  select id into p from public.mantenimiento_preventivos where medidor = 'ODOMETRO_KM' limit 1;
  select estado into est from public.vw_mantenimiento_preventivos_item where item_id = v and preventivo_id = p;
  assert est = 'PENDIENTE', 'sin service: ' || est;
  perform pg_temp.motivo(public.rpc_mantenimiento_preventivo_ejecutar(2, p, v, null), 'FALTA_VALOR_MEDIDOR');
  perform pg_temp.ok(public.rpc_mantenimiento_preventivo_ejecutar(2, p, v, 1000, 'Taller Rossi', 'Aceite 15W40'));
  assert (select valor from public.vw_mantenimiento_lecturas_actuales where item_id = v and medidor = 'ODOMETRO_KM') = 1000,
         'el service registra la lectura';
  select estado into est from public.vw_mantenimiento_preventivos_item where item_id = v and preventivo_id = p;
  assert est = 'AL_DIA', 'recién hecho: ' || est;
  perform pg_temp.ok(public.rpc_mantenimiento_lectura_registrar(2, v, 'ODOMETRO_KM', 10200));
  select estado into est from public.vw_mantenimiento_preventivos_item where item_id = v and preventivo_id = p;
  assert est = 'POR_VENCER', 'faltan 800 km: ' || est;
  perform pg_temp.ok(public.rpc_mantenimiento_lectura_registrar(2, v, 'ODOMETRO_KM', 11000));
  select estado into est from public.vw_mantenimiento_preventivos_item where item_id = v and preventivo_id = p;
  assert est = 'VENCIDA', 'pasado de km: ' || est;
  assert exists (select 1 from jsonb_array_elements(public.mantenimiento_get_estado_general(v)->'motivos') m
                  where m->>'frecuencia' = 'PREVENTIVO'), 'el motor ve el preventivo vencido';
end $$;

-- @@ control de inventario: validaciones, novedades y NO toca el stock
do $$
declare u uuid; r jsonb; antes jsonb; despues jsonb; items jsonb; plan jsonb; falt uuid;
begin
  select id into u from public.inventario_ubicaciones where codigo = 'A1';
  plan := public.fs_control_planilla(u);
  assert (plan->>'ok')::boolean and jsonb_array_length(plan->'grupos') >= 2, 'planilla: ' || plan::text;
  select jsonb_agg(to_jsonb(i) - 'updated_at' order by id) into antes from public.inventario_cuartel i where ubicacion_id = u;
  select jsonb_agg(jsonb_build_object('item_id', item_id, 'estado', 'PRESENTE')) into items
    from public.vw_inventario_control_items_esperados where ubicacion_id = u;
  perform pg_temp.motivo(public.rpc_inventario_control_registrar(2, u, items - 0), 'ITEMS_INCOMPLETOS');
  falt := (items->0->>'item_id')::uuid;
  items := jsonb_set(items, '{0,estado}', '"FALTANTE"');
  perform pg_temp.motivo(public.rpc_inventario_control_registrar(2, u, items), 'FALTA_OBSERVACION');
  items := jsonb_set(items, '{0,observacion}', '"No estaba en el cajón"');
  perform pg_temp.motivo(public.rpc_inventario_control_registrar(2, u,
            items || jsonb_build_array(jsonb_build_object('item_id', (select id from public.inventario_cuartel where codigo_qr='A2-01'),
                                                          'estado', 'PRESENTE'))), 'ITEM_AJENO');
  r := pg_temp.ok(public.rpc_inventario_control_registrar(2, u, items, 'Control semanal', null, gen_random_uuid(), 'MOVIL',
                                                          '{"metodo":"LEGAJO_PIN"}'));
  assert r->>'resultado' = 'CON_NOVEDADES' and (r->>'faltantes')::int = 1, 'resultado: ' || r::text;
  select jsonb_agg(to_jsonb(i) - 'updated_at' order by id) into despues from public.inventario_cuartel i where ubicacion_id = u;
  assert antes = despues, 'el control modificó el inventario';
  assert exists (select 1 from public.vw_inventario_novedades where item_id = falt and estado = 'FALTANTE'), 'novedad vigente';
  assert (select semaforo from public.vw_inventario_control_estado where ubicacion_id = u) = 'VERDE';
  assert (public.fs_verificar_huella('CONTROL', r->>'control_id')->>'integro')::boolean, 'huella del control';
  assert (select firma_legajo from public.inventario_controles where id = (r->>'control_id')::uuid) = '200';
end $$;

-- @@ ERA: alta solo ADMIN, nominal 2216 PSI por defecto, serie única
do $$
declare dep uuid; r jsonb;
begin
  select id into dep from public.inventario_ubicaciones where codigo = 'DEP';
  perform pg_temp.motivo(public.rpc_era_cilindro_guardar(2, null, jsonb_build_object('ubicacion_id', dep, 'numero_serie', 'S1')),
                         'OPERADOR_NO_ADMIN');
  perform pg_temp.motivo(public.rpc_era_cilindro_guardar(1, null, jsonb_build_object('ubicacion_id', dep)), 'FALTA_NUMERO_SERIE');
  r := pg_temp.ok(public.rpc_era_cilindro_guardar(1, null, jsonb_build_object(
         'ubicacion_id', dep, 'numero_serie', 'era-001', 'material', 'COMPUESTO',
         'vencimiento_prueba_hidraulica', (current_date + 400)::text)));
  assert (r->'cilindro'->>'presion_nominal')::numeric = 2216 and r->'cilindro'->>'unidad_presion' = 'PSI', r::text;
  assert r->'item'->>'codigo_qr' = 'DEP-01' and r->'item'->>'categoria' = 'PROTECCION_RESPIRATORIA', r::text;
  perform pg_temp.motivo(public.rpc_era_cilindro_guardar(1, null, jsonb_build_object('ubicacion_id', dep, 'numero_serie', 'ERA-001')),
                         'SERIE_DUPLICADA');
  r := pg_temp.ok(public.rpc_era_cilindro_guardar(1, null, jsonb_build_object(
         'ubicacion_id', dep, 'numero_serie', 'ERA-300', 'unidad_presion', 'BAR')));
  assert (r->'cilindro'->>'presion_nominal')::numeric = 300, 'tubo de 300 bar: ' || r::text;
  perform pg_temp.motivo(public.rpc_era_cilindro_guardar(1, null, jsonb_build_object(
         'ubicacion_id', dep, 'numero_serie', 'ERA-X', 'unidad_presion', 'BAR', 'presion_nominal', 2216)), 'DATOS_INVALIDOS');
end $$;

-- @@ ERA: recarga firmada y reglas de seguridad
do $$
declare c uuid; r jsonb; ok boolean;
begin
  select id into c from public.inventario_cuartel where numero_serie = 'ERA-001';
  r := pg_temp.ok(public.rpc_era_recarga_registrar(2, c, 300, 2200, 'Bauer', null, null, gen_random_uuid(), 'MOVIL',
                                                   '{"metodo":"LEGAJO_PIN"}'));
  assert r->>'resultado' = 'COMPLETA' and (r->>'porcentaje_carga')::numeric = 99.3, r::text;
  r := pg_temp.ok(public.rpc_era_recarga_registrar(2, c, 300, 1500));
  assert r->>'resultado' = 'PARCIAL', r::text;
  perform pg_temp.motivo(public.rpc_era_recarga_registrar(2, c, 2000, 1000), 'PRESION_FINAL_MENOR');
  perform pg_temp.motivo(public.rpc_era_recarga_registrar(2, c, 300, 2500), 'SOBREPRESION');
  assert (public.fs_verificar_huella('RECARGA', r->>'recarga_id')->>'integro')::boolean, 'huella de la recarga';
  begin update public.era_recargas set presion_final = 2216 where id = (r->>'recarga_id')::uuid; ok := false;
  exception when insufficient_privilege then ok := true; end;
  assert ok, 'la recarga se pudo modificar';
end $$;

-- @@ ERA: prueba hidráulica vencida bloquea la recarga y saca de servicio
do $$
declare c uuid; dep uuid; r jsonb;
begin
  select id into c from public.inventario_cuartel where numero_serie = 'ERA-001';
  select id into dep from public.inventario_ubicaciones where codigo = 'DEP';
  perform pg_temp.ok(public.rpc_era_cilindro_guardar(1, c, jsonb_build_object(
    'ubicacion_id', dep, 'numero_serie', 'ERA-001', 'ultima_prueba_hidraulica', (current_date - 2000)::text,
    'vencimiento_prueba_hidraulica', (current_date - 1)::text)));
  perform pg_temp.motivo(public.rpc_era_recarga_registrar(2, c, 300, 2200), 'PRUEBA_HIDRAULICA_VENCIDA');
  assert (select estado from public.inventario_cuartel where id = c) = 'FUERA_DE_SERVICIO', 'motor ERA';
  assert (select estado_prueba from public.vw_era_cilindros where item_id = c) = 'VENCIDA';
end $$;

-- @@ huella: una alteración por fuera de las reglas se detecta
do $$
declare rid uuid;
begin
  select id into rid from public.era_recargas order by registrado_at limit 1;
  alter table public.era_recargas disable trigger era_recargas_inmutable;
  update public.era_recargas set presion_final = 2216 where id = rid;
  alter table public.era_recargas enable trigger era_recargas_inmutable;
  assert not (public.fs_verificar_huella('RECARGA', rid::text)->>'integro')::boolean, 'la adulteración no se detectó';
end $$;

-- @@ móvil: credencial, PIN sin sincronizar y bloqueo por intentos
do $$
declare r jsonb; i integer;
begin
  perform pg_temp.motivo(public.movil_credencial('999', '1.1.1.1'), 'CREDENCIALES_INVALIDAS');
  perform pg_temp.motivo(public.movil_credencial('300', '1.1.1.1'), 'CREDENCIALES_INVALIDAS');   -- inactivo
  perform pg_temp.motivo(public.movil_credencial('200', '1.1.1.1'), 'SIN_PIN_SINCRONIZADO');
  update public.personal_cloud set pin_hash = 'aa$bb' where id = 2;
  r := pg_temp.ok(public.movil_credencial(' 200 ', '1.1.1.1'));
  assert r->>'pin_hash' = 'aa$bb' and (r->>'personal_id')::int = 2;
  for i in 1..5 loop perform public.movil_registrar_intento('200', 2, '1.1.1.1', 'x', false, 'PIN_INCORRECTO'); end loop;
  perform pg_temp.motivo(public.movil_credencial('200', '9.9.9.9'), 'BLOQUEADO');
end $$;

-- @@ móvil: sesiones
do $$
declare t text := repeat('ab', 32); r jsonb;
begin
  perform pg_temp.motivo(public.movil_sesion_crear(1, 'corto', null, null), 'TOKEN_INVALIDO');
  perform pg_temp.ok(public.movil_sesion_crear(1, t, '1.1.1.1', 'Android'));
  r := pg_temp.ok(public.movil_sesion_validar(t));
  assert r->>'legajo' = 'A100' and r->>'rol' = 'ADMIN';
  perform public.movil_sesion_cerrar(t);
  perform pg_temp.motivo(public.movil_sesion_validar(t), 'SESION_VENCIDA');
end $$;

-- @@ móvil: panel del QR para móvil, ítem, ERA, depósito y códigos inválidos
do $$
declare r jsonb;
begin
  r := pg_temp.ok(public.fs_panel_qr('a1'));
  assert r->>'tipo' = 'MOVIL' and r ? 'control' and jsonb_array_length(r->'tareas') > 0
         and jsonb_array_length(r->'preventivos') > 0 and jsonb_array_length(r->'lecturas') = 1, r::text;
  assert r->'frecuencias'->0->>'frecuencia' = 'DIARIA', 'orden de cadencias';
  r := pg_temp.ok(public.fs_panel_qr('A1-02'));
  assert r->>'tipo' = 'ITEM' and (r->'item'->>'cantidad')::int = 3, r::text;
  r := pg_temp.ok(public.fs_panel_qr('DEP-01'));
  assert r->>'tipo' = 'ERA' and r->'era'->>'estado_prueba' = 'VENCIDA' and jsonb_array_length(r->'recargas') = 2, r::text;
  r := pg_temp.ok(public.fs_panel_qr('DEP'));
  assert r->>'tipo' = 'UBICACION', r::text;
  perform pg_temp.motivo(public.fs_panel_qr('NOEXISTE-9'), 'CODIGO_DESCONOCIDO');
  perform pg_temp.motivo(public.fs_panel_qr('A1-03'), 'DADO_DE_BAJA');
end $$;

-- @@ permisos: anon y authenticated no ven nada
do $$
begin
  assert not has_table_privilege('anon', 'public.era_recargas', 'select');
  assert not has_table_privilege('authenticated', 'public.inventario_controles', 'select');
  assert not has_function_privilege('anon', 'public.fs_panel_qr(text)', 'execute');
  assert not has_function_privilege('anon', 'public.movil_credencial(text, text)', 'execute');
  assert has_function_privilege('service_role', 'public.rpc_era_recarga_registrar(integer, uuid, numeric, numeric, text, text, timestamptz, uuid, text, jsonb)', 'execute');
  assert not has_table_privilege('service_role', 'public.movil_sesiones', 'select');
end $$;

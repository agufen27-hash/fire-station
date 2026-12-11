-- Pruebas de 20261211150000_mantenimiento_tareas_csv (importación de tareas desde CSV).
-- Corren en PGlite con tools/pglite_migraciones/run.mjs, DESPUÉS de las otras pruebas
-- (el estado se acumula): usan ubicaciones propias con códigos TM*/TC*.

-- @@ csv: preparación
insert into public.personal_cloud (id, legajo, nombre_completo, rol, activo) values
  (1, 'A100', 'PEREZ, ANA', 'ADMIN', true),
  (2, '200', 'GOMEZ, LUIS', 'BOMBERO', true)
on conflict (id) do nothing;
create or replace function pg_temp.ok(r jsonb) returns jsonb language plpgsql as $$
begin
  if not coalesce((r->>'ok')::boolean, false) then raise exception 'se esperaba ok y vino %', r; end if;
  return r;
end $$;
create or replace function pg_temp.motivo(r jsonb, esperado text) returns void language plpgsql as $$
begin
  if coalesce(r->>'motivo', '') <> esperado then raise exception 'se esperaba % y vino %', esperado, r; end if;
end $$;
select pg_temp.ok(public.rpc_inventario_ubicacion_guardar(1, null, '{"codigo":"TM250","nombre":"Bomba Test-250"}'));
select pg_temp.ok(public.rpc_inventario_ubicacion_guardar(1, null,
  '{"codigo":"TCD","nombre":"Base Norte - Depósito","tipo":"DEPOSITO"}'));
select pg_temp.ok(public.rpc_inventario_ubicacion_guardar(1, null, '{"codigo":"TVIEJ","nombre":"Unidad Vieja"}'));
select pg_temp.ok(public.rpc_inventario_ubicacion_baja(1,
  (select id from public.inventario_ubicaciones where codigo = 'TVIEJ'), 'Vendida'));
create or replace function pg_temp.fila(n integer, codigo text, unidad text, frec text, etiqueta text,
                                        plazo integer, prioridad text, amarillo integer, titulo text,
                                        vence text default 'ULTIMA_REALIZACION') returns jsonb language sql as $$
  select jsonb_build_object('fila', n, 'codigo', codigo, 'unidad', unidad, 'frecuencia', frec,
                            'frecuencia_etiqueta', etiqueta, 'plazo_dias', plazo, 'prioridad', prioridad,
                            'amarillo_dias', amarillo, 'bloque', '1. Vehículo', 'ubicacion_detalle', 'Cabina',
                            'titulo', titulo, 'descripcion', 'Criterio OK de ' || titulo,
                            'tiempo_estimado_min', 5, 'vence_desde', vence)
$$;

-- @@ csv: normalización de unidades (guiones largos y espacios)
do $$
begin
  assert public.fs_normalizar_unidad('Cuartel Central – Depósito') = public.fs_normalizar_unidad('cuartel  central - Depósito');
  assert public.fs_normalizar_unidad(' MAN TGM—250 ') = 'man tgm-250', public.fs_normalizar_unidad(' MAN TGM—250 ');
  assert public.fs_normalizar_unidad('MAN TGM - 250') = 'man tgm-250';
end $$;

-- @@ csv: un bombero no puede importar
select pg_temp.motivo(public.rpc_mantenimiento_importar_tareas(2,
  jsonb_build_array(pg_temp.fila(2, 'X-1', 'Bomba Test-250', 'SEMANAL', 'Semanal', 7, 'ALTA', 2, 'Algo')),
  'x.csv'), 'OPERADOR_NO_ADMIN');

-- @@ csv: unidad inexistente o dada de baja rechaza TODO e informa las unidades vigentes
do $$
declare r jsonb;
begin
  r := public.rpc_mantenimiento_importar_tareas(1, jsonb_build_array(
         pg_temp.fila(2, 'T-OK', 'Bomba Test-250', 'SEMANAL', 'Semanal', 7, 'ALTA', 2, 'Válida'),
         pg_temp.fila(3, 'T-MAL', 'Bomba Test-999', 'SEMANAL', 'Semanal', 7, 'ALTA', 2, 'Unidad inexistente'),
         pg_temp.fila(4, 'T-BAJA', 'Unidad Vieja', 'MENSUAL', 'Mensual', 30, 'MEDIA', 5, 'Unidad de baja'),
         pg_temp.fila(5, 'T-AMA', 'Bomba Test-250', 'MENSUAL', 'Mensual', 30, 'MEDIA', 30, 'Amarillo = plazo')),
         'tareas.csv');
  perform pg_temp.motivo(r, 'FILA_INVALIDA');
  assert jsonb_array_length(r->'errores') = 3, 'errores: ' || (r->'errores')::text;
  assert (r->'errores'->0->>'fila')::int = 3 and r->'errores'->0->>'unidad' = 'Bomba Test-999', (r->'errores')::text;
  assert r->'errores'->1->>'detalle' like '%Unidad Vieja%no existe o no está vigente%', (r->'errores')::text;
  assert r->'errores'->2->>'detalle' like 'Amarillo%menor%', (r->'errores')::text;
  assert r->'unidades_disponibles' @> '[{"nombre":"Bomba Test-250"}]', (r->'unidades_disponibles')::text;
  assert not (r->'unidades_disponibles' @> '[{"nombre":"Unidad Vieja"}]'), 'una unidad de baja no es vigente';
  assert not exists (select 1 from public.mantenimiento_tareas where codigo_externo like 'T-%'), 'no debía escribir nada';
end $$;

-- @@ csv: IDs repetidos y datos inválidos
do $$
declare r jsonb;
begin
  r := public.rpc_mantenimiento_importar_tareas(1, jsonb_build_array(
         pg_temp.fila(2, 'R-1', 'Bomba Test-250', 'SEMANAL', 'Semanal', 7, 'ALTA', 2, 'A'),
         pg_temp.fila(3, 'r-1', 'Bomba Test-250', 'SEMANAL', 'Semanal', 7, 'ALTA', 2, 'B'),
         pg_temp.fila(4, 'R-2', 'Bomba Test-250', 'QUINCENAL', 'Quincenal', 15, 'ALTA', 2, 'C'),
         pg_temp.fila(5, 'R-3', 'Bomba Test-250', 'SEMANAL', 'Semanal', 7, 'URGENTE', 2, 'D'),
         pg_temp.fila(6, 'R-4', 'Bomba Test-250', 'SEMANAL', 'Semanal', 7, 'ALTA', 2, '', 'ULTIMA_REALIZACION')),
         'tareas.csv');
  perform pg_temp.motivo(r, 'FILA_INVALIDA');
  assert jsonb_array_length(r->'errores') = 5, (r->'errores')::text;
  assert r->'errores'->0->>'detalle' like '%repetido%' and r->'errores'->1->>'detalle' like '%repetido%';
  assert r->'errores'->2->>'detalle' = 'Frecuencia inválida';
  assert r->'errores'->3->>'detalle' like 'Prioridad inválida%';
  assert r->'errores'->4->>'detalle' = 'falta la Tarea';
end $$;

-- @@ csv: alta de checklist y programadas por unidad (código o nombre con guion largo)
do $$
declare r jsonb; v record; raiz uuid;
begin
  r := pg_temp.ok(public.rpc_mantenimiento_importar_tareas(1, jsonb_build_array(
         pg_temp.fila(2, 'M250-S-01', 'Bomba Test-250', 'SEMANAL', 'Semanal', 7, 'CRITICA', 2, 'Nivel de combustible'),
         pg_temp.fila(3, 'M250-M-01', 'bomba test-250', 'MENSUAL', 'Mensual', 30, 'ALTA', 5, 'Baterías'),
         pg_temp.fila(4, 'M250-A-01', 'TM250', 'PROGRAMADA', 'Programada – Anual', 365, 'CRITICA', 45, 'VTV / RTO',
                      'FECHA_CERTIFICADO'),
         pg_temp.fila(5, 'DEP-S-01', 'Base Norte – Depósito', 'SEMANAL', 'Semanal', 7, 'MEDIA', 2, 'Orden del depósito')),
         'Tareas_Mantenimiento_FireStation.csv', 'abc123'));
  assert (r->>'creadas')::int = 4 and (r->>'actualizadas')::int = 0 and (r->>'movidas')::int = 0, r::text;
  assert (r->>'activos_unidad_creados')::int = 1, 'el depósito necesitaba su activo raíz: ' || r::text;

  select * into v from public.mantenimiento_tareas where codigo_externo = 'M250-S-01' and activo;
  assert v.critica and v.prioridad = 'CRITICA' and v.plazo_dias = 7 and v.amarillo_dias = 2 and v.orden = 2;
  assert v.ubicacion_id = (select id from public.inventario_ubicaciones where codigo = 'TM250');
  select * into v from public.mantenimiento_preventivos where codigo_externo = 'M250-A-01' and activo;
  assert v.intervalo_dias = 365 and v.aviso_dias = 45 and v.critica and v.vence_desde = 'FECHA_CERTIFICADO'
         and v.frecuencia_etiqueta = 'Programada – Anual', 'preventivo mal creado';

  -- Se aplican al activo raíz de la unidad (vehículo del móvil / activo del depósito).
  select id into raiz from public.inventario_cuartel where codigo_qr = 'TM250';
  assert (select count(*) from public.vw_mantenimiento_tareas_item where item_id = raiz
           and codigo_externo in ('M250-S-01', 'M250-M-01')) = 2;
  assert exists (select 1 from public.vw_mantenimiento_preventivos_item where item_id = raiz
                  and codigo_externo = 'M250-A-01' and estado = 'PENDIENTE');
  assert exists (select 1 from public.vw_mantenimiento_tareas_item t
                   join public.inventario_cuartel i on i.id = t.item_id
                  where i.codigo_qr = 'TCD' and i.categoria = 'OTRO' and t.codigo_externo = 'DEP-S-01');
  -- Auditoría
  assert exists (select 1 from public.mantenimiento_importaciones
                  where archivo = 'Tareas_Mantenimiento_FireStation.csv' and operador_id = 1
                    and huella_archivo = 'abc123' and tareas_creadas = 4);
  assert exists (select 1 from public.inventario_auditoria where tabla = 'mantenimiento_importaciones'
                  and operador_id = 1);
end $$;

-- @@ csv: umbrales propios (plazo 7 / amarillo 2 = 🟡 desde el día 5, 🔴 desde el 8)
do $$
begin
  assert public.fs_estado_por_umbrales(4, false, 5, 8) = 'AL_DIA';
  assert public.fs_estado_por_umbrales(5, false, 5, 8) = 'POR_VENCER';
  assert public.fs_estado_por_umbrales(7, false, 5, 8) = 'POR_VENCER';
  assert public.fs_estado_por_umbrales(8, false, 5, 8) = 'VENCIDA';
  assert public.fs_estado_por_umbrales(0, true, 5, 8) = 'PENDIENTE';
end $$;

-- @@ csv: reimportar actualiza por ID sin perder historial ni el semáforo
do $$
declare
  r jsonb; raiz uuid; t_sem uuid; t_men uuid; p_anual uuid; reg uuid; antes record;
begin
  select id into raiz from public.inventario_cuartel where codigo_qr = 'TM250';
  select id into t_sem from public.mantenimiento_tareas where codigo_externo = 'M250-S-01' and activo;
  select id into t_men from public.mantenimiento_tareas where codigo_externo = 'M250-M-01' and activo;
  select id into p_anual from public.mantenimiento_preventivos where codigo_externo = 'M250-A-01' and activo;

  -- Un checklist semanal y un service anual registrados.
  r := pg_temp.ok(public.rpc_mantenimiento_registrar(2, raiz, 'SEMANAL',
         (select jsonb_agg(jsonb_build_object('tarea_id', tarea_id, 'estado', 'OK'))
            from public.vw_mantenimiento_tareas_item where item_id = raiz and frecuencia = 'SEMANAL'),
         ''));
  reg := (r->>'registro_id')::uuid;
  perform pg_temp.ok(public.rpc_mantenimiento_preventivo_ejecutar(2, p_anual, raiz, null, 'Taller X', 'Oblea OK'));
  select estado_tarea, ultima_fecha into antes from public.vw_mantenimiento_tareas_item
   where item_id = raiz and tarea_id = t_sem;
  assert antes.estado_tarea = 'AL_DIA', 'tras el checklist: ' || antes.estado_tarea;

  -- Reimportación: cambia el texto de la semanal, la mensual pasa a programada, la anual igual.
  r := pg_temp.ok(public.rpc_mantenimiento_importar_tareas(1, jsonb_build_array(
         pg_temp.fila(2, 'M250-S-01', 'Bomba Test-250', 'SEMANAL', 'Semanal', 7, 'CRITICA', 2, 'Nivel de combustible (3/4)'),
         pg_temp.fila(3, 'M250-M-01', 'Bomba Test-250', 'PROGRAMADA', 'Programada – Trimestral', 90, 'ALTA', 10, 'Baterías'),
         pg_temp.fila(4, 'M250-A-01', 'TM250', 'PROGRAMADA', 'Programada – Anual', 365, 'CRITICA', 45, 'VTV / RTO',
                      'FECHA_CERTIFICADO'),
         pg_temp.fila(5, 'DEP-S-01', 'Base Norte – Depósito', 'SEMANAL', 'Semanal', 7, 'MEDIA', 2, 'Orden del depósito')),
         'Tareas_Mantenimiento_FireStation.csv'));
  assert (r->>'actualizadas')::int = 1 and (r->>'sin_cambios')::int = 2 and (r->>'movidas')::int = 1
         and (r->>'creadas')::int = 0 and (r->>'activos_unidad_creados')::int = 0, r::text;

  -- Misma tarea (mismo id), historial y semáforo intactos.
  assert (select id from public.mantenimiento_tareas where codigo_externo = 'M250-S-01' and activo) = t_sem;
  assert (select titulo from public.mantenimiento_tareas where id = t_sem) = 'Nivel de combustible (3/4)';
  assert exists (select 1 from public.mantenimiento_registro_tareas where registro_id = reg and tarea_id = t_sem);
  assert (select estado_tarea from public.vw_mantenimiento_tareas_item where item_id = raiz and tarea_id = t_sem) = 'AL_DIA';
  assert (select ultima_fecha from public.vw_mantenimiento_preventivos_item
           where item_id = raiz and preventivo_id = p_anual) is not null, 'el service anual se perdió';
  assert (select estado from public.vw_mantenimiento_preventivos_item
           where item_id = raiz and preventivo_id = p_anual) = 'AL_DIA';
  -- La mensual pasó a programada: la vieja quedó inactiva (con su historial) y existe el preventivo.
  assert not (select activo from public.mantenimiento_tareas where id = t_men);
  assert exists (select 1 from public.mantenimiento_preventivos
                  where codigo_externo = 'M250-M-01' and activo and intervalo_dias = 90 and aviso_dias = 10);
  assert (select count(*) from public.mantenimiento_importaciones) = 2;
end $$;

-- @@ csv: el ABM manual respeta el alcance por unidad
do $$
declare t uuid; u uuid; r jsonb;
begin
  select id, ubicacion_id into t, u from public.mantenimiento_tareas where codigo_externo = 'M250-S-01' and activo;
  r := pg_temp.ok(public.rpc_mantenimiento_tarea_guardar(1, t, jsonb_build_object(
         'titulo', 'Combustible', 'frecuencia', 'SEMANAL', 'critica', false, 'ubicacion_id', u)));
  assert r->'tarea'->>'prioridad' = 'ALTA' and r->'tarea'->>'codigo_externo' = 'M250-S-01', r::text;
  perform pg_temp.motivo(public.rpc_mantenimiento_tarea_guardar(1, t, jsonb_build_object(
         'titulo', 'X', 'frecuencia', 'SEMANAL', 'categoria', 'VEHICULO', 'ubicacion_id', u)), 'ALCANCE_INVALIDO');
end $$;

-- @@ csv: anon y authenticated no pueden ejecutarla
do $$
begin
  assert not has_function_privilege('anon', 'public.rpc_mantenimiento_importar_tareas(integer, jsonb, text, text)', 'execute');
  assert not has_function_privilege('authenticated', 'public.rpc_mantenimiento_importar_tareas(integer, jsonb, text, text)', 'execute');
  assert has_function_privilege('service_role', 'public.rpc_mantenimiento_importar_tareas(integer, jsonb, text, text)', 'execute');
  assert not has_table_privilege('anon', 'public.mantenimiento_importaciones', 'select');
end $$;

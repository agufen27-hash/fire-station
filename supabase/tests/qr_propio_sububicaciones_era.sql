-- Pruebas de 20261214201404_qr_propio_sububicaciones_era (código QR propio de los
-- cajones y apertura de cilindros ERA por N° de serie). Corren en PGlite con
-- tools/pglite_migraciones/run.mjs DESPUÉS de las otras pruebas: usan la
-- ubicación propia QX (y QI para el importador).

-- @@ qr: preparación
insert into public.personal_cloud (id, legajo, nombre_completo, rol, activo) values
  (81, 'QR1', 'ADMIN, QR', 'ADMIN', true)
on conflict (id) do nothing;
create or replace function pg_temp.ok(r jsonb) returns jsonb language plpgsql as $$
begin
  if not coalesce((r->>'ok')::boolean, false) then raise exception 'se esperaba ok y vino %', r; end if;
  return r;
end $$;
do $$
begin
  perform pg_temp.ok(public.rpc_inventario_ubicacion_guardar(81, null, '{"codigo":"QX","nombre":"Cisterna QX"}'));
end $$;

-- @@ qr: cada cajón nuevo recibe su código propio <UNIDAD>-S<nn>
do $$
declare u uuid := (select id from public.inventario_ubicaciones where codigo = 'QX'); r jsonb;
begin
  r := pg_temp.ok(public.rpc_inventario_sububicacion_guardar(81, null,
         jsonb_build_object('ubicacion_id', u, 'nombre', 'Cajón 1', 'orden', 10)));
  assert r->'sububicacion'->>'codigo' = 'QX-S01', r::text;
  r := pg_temp.ok(public.rpc_inventario_sububicacion_guardar(81, null,
         jsonb_build_object('ubicacion_id', u, 'nombre', 'Bolso de Trauma', 'orden', 20)));
  assert r->'sububicacion'->>'codigo' = 'QX-S02', r::text;
  -- Las creadas por las pruebas anteriores (A1…) también tienen código.
  assert not exists (select 1 from public.inventario_sububicaciones where codigo is null), 'quedó un cajón sin código';
end $$;

-- @@ qr: el código es estable (renombrar no lo cambia, no se puede editar) y no se reutiliza
do $$
declare
  u  uuid := (select id from public.inventario_ubicaciones where codigo = 'QX');
  s1 uuid := (select id from public.inventario_sububicaciones where codigo = 'QX-S01');
  s2 uuid := (select id from public.inventario_sububicaciones where codigo = 'QX-S02');
  r  jsonb;
begin
  perform pg_temp.ok(public.rpc_inventario_sububicacion_guardar(81, s1, '{"nombre":"Cajón 1 (izq.)"}'));
  assert (select codigo from public.inventario_sububicaciones where id = s1) = 'QX-S01';
  begin
    update public.inventario_sububicaciones set codigo = 'QX-S99' where id = s1;
    raise exception 'debía rechazar el cambio de código';
  exception when check_violation then null;
  end;
  perform pg_temp.ok(public.rpc_inventario_sububicacion_baja(81, s2, 'roto'));
  r := pg_temp.ok(public.rpc_inventario_sububicacion_guardar(81, null,
         jsonb_build_object('ubicacion_id', u, 'nombre', 'Bolso de Trauma', 'orden', 30)));
  assert r->'sububicacion'->>'codigo' = 'QX-S03', 'reutilizó un código dado de baja: ' || r::text;
end $$;

-- @@ qr: sin colisiones con ítems (en ninguno de los dos sentidos)
do $$
declare u uuid := (select id from public.inventario_ubicaciones where codigo = 'QX'); r jsonb;
begin
  -- Un ítem que ya usa QX-S04 hace saltear ese número.
  insert into public.inventario_cuartel (codigo_qr, nombre, categoria, ubicacion, ubicacion_id, numero_correlativo)
  values ('QX-S04', 'Etiqueta vieja', 'OTRO', 'Cisterna QX', u, 4);
  r := pg_temp.ok(public.rpc_inventario_sububicacion_guardar(81, null,
         jsonb_build_object('ubicacion_id', u, 'nombre', 'Techo')));
  assert r->'sububicacion'->>'codigo' = 'QX-S05', r::text;
  -- Un ítem no puede tomar el código de un cajón.
  begin
    insert into public.inventario_cuartel (codigo_qr, nombre, categoria, ubicacion, ubicacion_id, numero_correlativo)
    values ('QX-S01', 'Choca', 'OTRO', 'Cisterna QX', u, 9);
    raise exception 'debía rechazar el código de un cajón';
  exception when unique_violation then null;
  end;
end $$;

-- @@ qr: el importador de Excel también crea cajones con código propio
do $$
declare r jsonb;
begin
  r := pg_temp.ok(public.rpc_inventario_importar(81, '[
        {"fila":2,"ubicacion":"Unidad QI","sububicacion":"Cabina","nombre":"Matafuego","categoria":"EQUIPAMIENTO"},
        {"fila":3,"ubicacion":"Unidad QI","sububicacion":"Caja trasera","nombre":"Pala","categoria":"HERRAMIENTA"}]',
       '[{"nombre":"Unidad QI","codigo":"QI","tipo":"MOVIL"}]', 'qi.xlsx'));
  assert (select array_agg(s.codigo order by s.codigo) from public.inventario_sububicaciones s
            join public.inventario_ubicaciones u on u.id = s.ubicacion_id where u.codigo = 'QI')
         = array['QI-S01', 'QI-S02']::varchar[], 'códigos del importador';
end $$;

-- @@ qr: escanear un cajón abre ESE cajón (ítems, novedades y control de su unidad)
do $$
declare u uuid := (select id from public.inventario_ubicaciones where codigo = 'QX');
        s1 uuid := (select id from public.inventario_sububicaciones where codigo = 'QX-S01'); r jsonb;
begin
  perform pg_temp.ok(public.rpc_inventario_guardar(81, null, jsonb_build_object(
    'nombre', 'Lanza', 'categoria', 'HERRAMIENTA', 'sububicacion_id', s1)));
  r := public.fs_panel_qr(' qx-s01 ');
  assert r->>'tipo' = 'SUBUBICACION' and r->'sububicacion'->>'nombre' = 'Cajón 1 (izq.)', r::text;
  assert r->'ubicacion'->>'codigo' = 'QX' and jsonb_array_length(r->'items') = 1, r::text;
  assert r->'items'->0->>'nombre' = 'Lanza' and r ? 'control', r::text;
  assert public.fs_panel_qr('QX-S02')->>'motivo' = 'DADO_DE_BAJA';
  -- El código de la unidad sigue abriendo la unidad (vehículo).
  assert public.fs_panel_qr('QX')->>'tipo' = 'MOVIL';
  -- La planilla de control identifica cada grupo con su cajón.
  r := public.fs_control_planilla(u);
  assert exists (select 1 from jsonb_array_elements(r->'grupos') g
                  where g->>'sububicacion_codigo' = 'QX-S01' and g->>'sububicacion_id' = s1::text), r::text;
end $$;

-- @@ qr: un cilindro ERA se abre por su código o por su N° de serie
do $$
declare u uuid := (select id from public.inventario_ubicaciones where codigo = 'QX'); r jsonb; codigo text;
begin
  r := pg_temp.ok(public.rpc_era_cilindro_guardar(81, null, jsonb_build_object(
         'ubicacion_id', u, 'numero_serie', 'MSA 778/12', 'vencimiento_prueba_hidraulica', (current_date + 300)::text)));
  codigo := (select codigo_qr from public.inventario_cuartel where numero_serie = 'MSA 778/12');
  assert codigo is not null, r::text;
  r := public.fs_panel_qr(codigo);
  assert r->>'tipo' = 'ERA' and r->>'resuelto_por' = 'CODIGO', r::text;
  r := public.fs_panel_qr('msa-778-12');
  assert r->>'tipo' = 'ERA' and r->>'resuelto_por' = 'SERIE' and r->'item'->>'codigo_qr' = codigo, r::text;
  assert r ? 'era', r::text;
  assert public.fs_panel_qr('NADA-999')->>'motivo' = 'CODIGO_DESCONOCIDO';
end $$;

-- @@ qr: fs_normalizar_unidad sigue igual (también con espacio duro)
do $$
begin
  assert public.fs_normalizar_unidad('Cuartel' || chr(160) || 'Central – Depósito') = 'cuartel central-depósito';
  assert public.fs_normalizar_unidad('  MAN   TGM—250 ') = 'man tgm-250';
end $$;

-- @@ qr: solo service_role ejecuta las funciones nuevas
do $$
begin
  assert not has_function_privilege('anon', 'public.fs_codigo_sububicacion_libre(uuid)', 'execute');
  assert not has_function_privilege('authenticated', 'public.fs_codigo_qr_ocupado(text)', 'execute');
  assert not has_function_privilege('anon', 'public.fs_panel_qr(text)', 'execute');
  assert has_function_privilege('service_role', 'public.fs_panel_qr(text)', 'execute');
end $$;

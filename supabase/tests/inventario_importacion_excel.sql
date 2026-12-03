-- Pruebas de 20261203133646_inventario_importacion_excel (importación masiva
-- desde Excel). Corren en PGlite con tools/pglite_migraciones/run.mjs.

-- @@ importación: preparación
insert into public.personal_cloud (id, legajo, nombre_completo, rol, activo) values
  (91, 'IMP1', 'ADMIN, IMPORTA', 'ADMIN', true),
  (92, 'IMP2', 'BOMBERO, NOIMPORTA', 'BOMBERO', true)
on conflict (id) do nothing;

-- @@ importación: un bombero no puede importar
do $$
begin
  assert public.rpc_inventario_importar(92, '[{"fila":2,"ubicacion":"X","sububicacion":"Y","nombre":"Z","categoria":"EPP"}]',
         '[]', 'a.xlsx')->>'motivo' = 'OPERADOR_NO_ADMIN';
end $$;

-- @@ importación: una fila inválida no escribe NADA e informa el número de fila
do $$
declare r jsonb; antes integer := (select count(*) from public.inventario_cuartel);
begin
  r := public.rpc_inventario_importar(91, '[
        {"fila":2,"ubicacion":"MAN TGM-250","sububicacion":"Cabina","codigo":"M250-C1.1","nombre":"Hacha","categoria":"HERRAMIENTA"},
        {"fila":3,"ubicacion":"MAN TGM-250","sububicacion":"Cabina","nombre":"Dea","categoria":"MEDICINA"}]',
       '[{"nombre":"MAN TGM-250","codigo":"M250","tipo":"MOVIL"}]', 'inv.xlsx');
  assert r->>'motivo' = 'FILA_INVALIDA' and (r->>'fila')::int = 3, r::text;
  r := public.rpc_inventario_importar(91, '[
        {"fila":2,"ubicacion":"MAN TGM-250","sububicacion":"Cabina","codigo":"M250-C1.1","nombre":"Hacha","categoria":"HERRAMIENTA"},
        {"fila":7,"ubicacion":"MAN TGM-250","sububicacion":"Cabina","codigo":"m250-c1.1","nombre":"Pala","categoria":"HERRAMIENTA"}]',
       '[]', 'inv.xlsx');
  assert r->>'motivo' = 'FILA_INVALIDA' and (r->>'fila')::int = 2 and r->>'detalle' like '%repetido%', r::text;
  assert (select count(*) from public.inventario_cuartel) = antes, 'escribió con errores';
  assert not exists (select 1 from public.inventario_ubicaciones where nombre = 'MAN TGM-250'), 'creó la ubicación';
end $$;

-- @@ importación: crea ubicaciones, sub-ubicaciones, respeta códigos y numera el resto
do $$
declare r jsonb; u record;
begin
  r := public.rpc_inventario_importar(91, '[
        {"fila":2,"ubicacion":"MAN TGM-250","sububicacion":"Cabina delantera","codigo":"M250-C1.1","nombre":"Dea","categoria":"MEDICO"},
        {"fila":3,"ubicacion":"MAN TGM-250","sububicacion":"Cabina delantera","codigo":"M250-C1.2","nombre":"Handy","categoria":"COMUNICACIONES","cantidad":2},
        {"fila":4,"ubicacion":"man tgm-250 ","sububicacion":"Cajón N° 5","nombre":"Cinta de peligro","categoria":"EQUIPAMIENTO"},
        {"fila":5,"ubicacion":"Cuartel Central - Depósito","sububicacion":"Estante 1","nombre":"Mangueras","categoria":"EQUIPAMIENTO","numero_serie":"S-9"},
        {"fila":6,"ubicacion":"Cuartel Central - Depósito","sububicacion":"Estante 1","nombre":"Pinza","categoria":"HERRAMIENTA"}]',
       '[{"nombre":"MAN TGM-250","codigo":"M250","tipo":"MOVIL"},
         {"nombre":"Cuartel Central - Depósito","codigo":"CCD","tipo":"DEPOSITO"}]', 'Inventario.xlsx', 'abc123');
  assert (r->>'ok')::boolean, r::text;
  assert (r->>'ubicaciones_creadas')::int = 2 and (r->>'sububicaciones_creadas')::int = 3
     and (r->>'items_creados')::int = 5, r::text;
  select * into u from public.inventario_ubicaciones where codigo = 'M250';
  assert u.tipo = 'MOVIL' and u.ultimo_correlativo = 1, 'móvil: ' || row_to_json(u)::text;
  assert exists (select 1 from public.inventario_cuartel where codigo_qr = 'M250' and categoria = 'VEHICULO'), 'sin vehículo';
  assert (select cantidad from public.inventario_cuartel where codigo_qr = 'M250-C1.2') = 2;
  assert (select ubicacion from public.inventario_cuartel where codigo_qr = 'M250-01') = 'MAN TGM-250 › Cajón N° 5';
  assert (select numero_serie from public.inventario_cuartel where codigo_qr = 'CCD-01') = 'S-9';
  assert exists (select 1 from public.inventario_cuartel where codigo_qr = 'CCD-02' and nombre = 'Pinza');
  assert not exists (select 1 from public.inventario_cuartel where codigo_qr = 'CCD'), 'un depósito no tiene vehículo';
  -- Auditoría: cada alta con el admin, más el registro de la importación.
  assert (select count(*) from public.inventario_auditoria where operador_id = 91 and tabla = 'inventario_cuartel') = 6;
  assert exists (select 1 from public.inventario_auditoria a join public.inventario_importaciones i on i.id = a.registro_id
                  where a.tabla = 'inventario_importaciones' and a.operador_id = 91 and i.items_creados = 5
                    and i.huella_archivo = 'abc123'), 'falta la auditoría de la importación';
end $$;

-- @@ importación: reimportar reutiliza la jerarquía, rechaza códigos existentes y no reutiliza números
do $$
declare r jsonb;
begin
  r := public.rpc_inventario_importar(91, '[
        {"fila":2,"ubicacion":"MAN TGM-250","sububicacion":"Cabina delantera","codigo":"M250-C1.1","nombre":"Dea","categoria":"MEDICO"}]',
       '[]', 'otra.xlsx');
  assert r->>'motivo' = 'FILA_INVALIDA' and r->>'detalle' like '%ya existe%', r::text;
  r := public.rpc_inventario_importar(91, '[
        {"fila":2,"ubicacion":"MAN TGM-250","sububicacion":"cajón n° 5","nombre":"Linterna","categoria":"EQUIPAMIENTO"}]',
       '[{"nombre":"MAN TGM-250","codigo":"OTRO","tipo":"DEPOSITO"}]', 'otra.xlsx');
  assert (r->>'ok')::boolean and (r->>'ubicaciones_creadas')::int = 0 and (r->>'sububicaciones_creadas')::int = 0, r::text;
  assert exists (select 1 from public.inventario_cuartel where codigo_qr = 'M250-02' and nombre = 'Linterna');
end $$;

-- @@ importación: código de ubicación ocupado toma una variante libre
do $$
declare r jsonb;
begin
  r := public.rpc_inventario_importar(91, '[
        {"fila":2,"ubicacion":"MAN TGM-250 bis","sububicacion":"Cabina","nombre":"Pala","categoria":"HERRAMIENTA"}]',
       '[{"nombre":"MAN TGM-250 bis","codigo":"M250","tipo":"MOVIL"}]', 'bis.xlsx');
  assert (r->>'ok')::boolean, r::text;
  assert exists (select 1 from public.inventario_ubicaciones where codigo = 'M2502' and nombre = 'MAN TGM-250 bis');
end $$;

-- @@ importación: anon y authenticated no pueden ejecutarla
do $$
begin
  assert not has_function_privilege('anon', 'public.rpc_inventario_importar(integer, jsonb, jsonb, text, text)', 'execute');
  assert not has_function_privilege('authenticated', 'public.rpc_inventario_importar(integer, jsonb, jsonb, text, text)', 'execute');
  assert not has_function_privilege('anon', 'public.huella_mantenimiento_registro(uuid)', 'execute');
end $$;

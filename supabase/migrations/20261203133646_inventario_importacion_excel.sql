-- =============================================================================
-- Inventario: importación masiva desde Excel (solo ADMIN, todo o nada).
--
--   * rpc_inventario_importar(operador, filas, ubicaciones, archivo, huella):
--     valida TODAS las filas antes de escribir y, si alguna falla, no escribe
--     nada y devuelve {ok:false, motivo:'FILA_INVALIDA', fila, detalle} con el
--     número de fila del Excel. Si todo es válido crea las ubicaciones y
--     sub-ubicaciones que falten (por nombre, sin distinguir mayúsculas), y
--     da de alta los ítems: respeta el código de la planilla (DAF-C1.1) o
--     asigna el próximo correlativo de la ubicación (nunca reutiliza números).
--     Todo corre en UNA transacción: un error a mitad de camino deshace todo.
--   * inventario_importaciones: una fila por carga (quién, archivo, SHA-256 del
--     archivo, cantidades). Su alta queda en inventario_auditoria (🕓 Historial)
--     junto con el alta de cada ubicación / sub-ubicación / ítem importado.
--   * Códigos con punto: el QR admite "DAF-C1.1" (sub-numeración de la planilla).
--   * Categoría nueva EQUIPAMIENTO (la planilla la usa para equipos generales).
--   * Endurecimiento: funciones SECURITY DEFINER auxiliares sin EXECUTE público.
-- =============================================================================

-- -----------------------------------------------------------------------------
-- Códigos y categorías
-- -----------------------------------------------------------------------------
alter table public.inventario_cuartel drop constraint inventario_cuartel_codigo_qr_check;
alter table public.inventario_cuartel
  add constraint inventario_cuartel_codigo_qr_check check (codigo_qr ~ '^[A-Z0-9][A-Z0-9.-]{1,39}$');

alter table public.inventario_cuartel drop constraint inventario_cuartel_categoria_check;
alter table public.inventario_cuartel
  add constraint inventario_cuartel_categoria_check
  check (categoria in ('VEHICULO', 'HERRAMIENTA', 'PROTECCION_RESPIRATORIA', 'EPP', 'COMUNICACIONES',
                       'RESCATE', 'MEDICO', 'EQUIPAMIENTO', 'OTRO'));
alter table public.mantenimiento_tareas drop constraint mantenimiento_tareas_categoria_check;
alter table public.mantenimiento_tareas
  add constraint mantenimiento_tareas_categoria_check
  check (categoria in ('VEHICULO', 'HERRAMIENTA', 'PROTECCION_RESPIRATORIA', 'EPP', 'COMUNICACIONES',
                       'RESCATE', 'MEDICO', 'EQUIPAMIENTO', 'OTRO'));
alter table public.mantenimiento_preventivos drop constraint mantenimiento_preventivos_categoria_check;
alter table public.mantenimiento_preventivos
  add constraint mantenimiento_preventivos_categoria_check
  check (categoria in ('VEHICULO', 'HERRAMIENTA', 'PROTECCION_RESPIRATORIA', 'EPP', 'COMUNICACIONES',
                       'RESCATE', 'MEDICO', 'EQUIPAMIENTO', 'OTRO'));

-- -----------------------------------------------------------------------------
-- Registro de cada importación
-- -----------------------------------------------------------------------------
create table public.inventario_importaciones (
  id                      uuid primary key default gen_random_uuid(),
  operador_id             integer not null references public.personal_cloud(id),
  archivo                 text not null check (length(trim(archivo)) between 1 and 255),
  huella_archivo          text,                  -- SHA-256 del .xlsx importado
  filas                   integer not null check (filas > 0),
  ubicaciones_creadas     integer not null,
  sububicaciones_creadas  integer not null,
  items_creados           integer not null,
  created_at              timestamptz not null default now()
);
create index inventario_importaciones_fecha_idx on public.inventario_importaciones (created_at desc);
create trigger inventario_importaciones_inmutable before update or delete on public.inventario_importaciones
  for each row execute function public.tg_registro_inmutable();
create trigger inventario_importaciones_auditar after insert on public.inventario_importaciones
  for each row execute function public.tg_inventario_auditar();

-- Código libre para una ubicación nueva: el sugerido (ej. "M250") o, si no es
-- válido o ya se usa (como ubicación o como QR de un ítem), una variante.
create or replace function public.inventario_codigo_ubicacion_libre(p_sugerido text)
returns text
language plpgsql
stable
set search_path = public
as $$
declare
  v_base  text := left(regexp_replace(upper(coalesce(p_sugerido, '')), '[^A-Z0-9]', '', 'g'), 6);
  v_cand  text;
  v_n     integer := 1;
begin
  if v_base !~ '^[A-Z]' then
    v_base := left('U' || v_base, 6);
  end if;
  if length(v_base) < 2 then
    v_base := rpad(v_base, 2, 'X');
  end if;
  v_cand := v_base;
  loop
    exit when v_cand ~ '^[A-Z][A-Z0-9]{1,5}$'
          and not exists (select 1 from public.inventario_ubicaciones where codigo = v_cand)
          and not exists (select 1 from public.inventario_cuartel where codigo_qr = v_cand);
    v_n := v_n + 1;
    v_cand := left(v_base, 6 - length(v_n::text)) || v_n;
  end loop;
  return v_cand;
end
$$;

-- -----------------------------------------------------------------------------
-- RPC de importación
-- p_filas: [{fila, ubicacion, sububicacion, codigo, nombre, categoria,
--            numero_serie, cantidad}]   (categoria ya en código: EPP, MEDICO...)
-- p_ubicaciones: [{nombre, codigo, tipo}]  código sugerido y tipo (MOVIL /
--            DEPOSITO / OTRO) para las ubicaciones que haya que crear.
-- -----------------------------------------------------------------------------
create or replace function public.rpc_inventario_importar(
  p_operador_id integer, p_filas jsonb, p_ubicaciones jsonb, p_archivo text, p_huella_archivo text default null)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_motivo    text := public.inventario_operador_motivo(p_operador_id);
  v_fila      integer;
  v_detalle   text;
  r           record;
  v_ubic      public.inventario_ubicaciones;
  v_sub_id    uuid;
  v_codigo    text;
  v_num       integer;
  v_corr      record;
  v_prop      jsonb;
  v_tipo      text;
  v_ubics     integer := 0;
  v_subs      integer := 0;
  v_items     integer := 0;
  v_imp       uuid;
begin
  if v_motivo is not null then
    return jsonb_build_object('ok', false, 'motivo', v_motivo);
  end if;
  if jsonb_typeof(p_filas) is distinct from 'array' or jsonb_array_length(p_filas) = 0 then
    return jsonb_build_object('ok', false, 'motivo', 'SIN_FILAS');
  end if;
  if jsonb_array_length(p_filas) > 5000 then
    return jsonb_build_object('ok', false, 'motivo', 'DEMASIADAS_FILAS');
  end if;
  if length(trim(coalesce(p_archivo, ''))) = 0 then
    return jsonb_build_object('ok', false, 'motivo', 'DATOS_INCOMPLETOS');
  end if;
  if p_ubicaciones is not null and jsonb_typeof(p_ubicaciones) <> 'array' then
    return jsonb_build_object('ok', false, 'motivo', 'DATOS_INVALIDOS');
  end if;

  -- 1) Validación de TODAS las filas antes de escribir (informa la primera).
  begin
    with f as (
      select x.*, count(*) over (partition by upper(trim(x.codigo))) as repetidos
        from jsonb_to_recordset(p_filas) as x(fila integer, ubicacion text, sububicacion text, codigo text,
                                              nombre text, categoria text, numero_serie text, cantidad integer)
    )
    select v.fila, v.detalle into v_fila, v_detalle
      from (
        select f.fila, case
          when f.fila is null then 'fila sin número'
          when length(trim(coalesce(f.ubicacion, ''))) = 0 then 'falta ubicacion_principal'
          when length(trim(coalesce(f.sububicacion, ''))) = 0 then 'falta sub_ubicacion'
          when length(trim(coalesce(f.nombre, ''))) = 0 then 'falta descripcion_item'
          when coalesce(f.categoria, '') not in ('HERRAMIENTA', 'PROTECCION_RESPIRATORIA', 'EPP', 'COMUNICACIONES',
                                                 'RESCATE', 'MEDICO', 'EQUIPAMIENTO', 'OTRO')
            then 'categoria_activo inválida'
          when length(trim(f.ubicacion)) > 80 then 'ubicacion_principal supera 80 caracteres'
          when length(trim(f.sububicacion)) > 80 then 'sub_ubicacion supera 80 caracteres'
          when length(trim(f.nombre)) > 120 then 'descripcion_item supera 120 caracteres'
          when length(trim(coalesce(f.numero_serie, ''))) > 100 then 'numero_serie supera 100 caracteres'
          when coalesce(f.cantidad, 1) not between 1 and 100000 then 'cantidad fuera de rango'
          when nullif(trim(coalesce(f.codigo, '')), '') is not null
               and upper(trim(f.codigo)) !~ '^[A-Z0-9][A-Z0-9.-]{1,39}$'
            then 'codigo_correlativo inválido (' || trim(f.codigo) || '): letras, números, guiones y puntos'
          when nullif(trim(coalesce(f.codigo, '')), '') is not null and f.repetidos > 1
            then 'el código ' || upper(trim(f.codigo)) || ' está repetido en la planilla'
          when exists (select 1 from public.inventario_cuartel i where i.codigo_qr = upper(trim(f.codigo)))
            then 'el código ' || upper(trim(f.codigo)) || ' ya existe en el inventario'
          end as detalle
          from f
      ) v
     where v.detalle is not null
     order by v.fila nulls first
     limit 1;
  exception
    when invalid_text_representation or numeric_value_out_of_range then
      return jsonb_build_object('ok', false, 'motivo', 'DATOS_INVALIDOS', 'detalle', sqlerrm);
  end;
  if v_detalle is not null then
    return jsonb_build_object('ok', false, 'motivo', 'FILA_INVALIDA', 'fila', v_fila, 'detalle', v_detalle);
  end if;

  -- 2) Escritura, en orden de fila. Cualquier error deshace TODO el bloque.
  begin
    perform public.fs_set_operador(p_operador_id);
    for r in
      select x.* from jsonb_to_recordset(p_filas) as x(fila integer, ubicacion text, sububicacion text, codigo text,
                                                      nombre text, categoria text, numero_serie text, cantidad integer)
       order by x.fila
    loop
      v_fila := r.fila;

      -- Ubicación (se reutiliza la activa con el mismo nombre)
      select * into v_ubic from public.inventario_ubicaciones
       where lower(trim(nombre)) = lower(trim(r.ubicacion)) and activo;
      if not found then
        v_prop := null;
        select e.value into v_prop from jsonb_array_elements(coalesce(p_ubicaciones, '[]'::jsonb)) as e(value)
         where lower(trim(e.value->>'nombre')) = lower(trim(r.ubicacion)) limit 1;
        v_tipo := coalesce(nullif(v_prop->>'tipo', ''), 'DEPOSITO');
        insert into public.inventario_ubicaciones (codigo, nombre, tipo, orden, creado_por_id, modificado_por_id)
        values (public.inventario_codigo_ubicacion_libre(coalesce(v_prop->>'codigo', r.ubicacion)), trim(r.ubicacion),
                v_tipo, (select coalesce(max(orden), 0) + 10 from public.inventario_ubicaciones),
                p_operador_id, p_operador_id)
        returning * into v_ubic;
        v_ubics := v_ubics + 1;
        if v_ubic.tipo = 'MOVIL' then
          -- El activo VEHICULO del móvil (correlativo 0, mismo QR que la ubicación).
          insert into public.inventario_cuartel
            (codigo_qr, nombre, categoria, ubicacion, ubicacion_id, numero_correlativo, creado_por_id, modificado_por_id)
          values (v_ubic.codigo, v_ubic.nombre, 'VEHICULO', v_ubic.nombre, v_ubic.id, 0, p_operador_id, p_operador_id);
        end if;
      end if;

      -- Sub-ubicación (se reutiliza la activa con el mismo nombre en esa ubicación)
      select id into v_sub_id from public.inventario_sububicaciones
       where ubicacion_id = v_ubic.id and lower(trim(nombre)) = lower(trim(r.sububicacion)) and activo;
      if not found then
        insert into public.inventario_sububicaciones (ubicacion_id, nombre, orden, creado_por_id, modificado_por_id)
        values (v_ubic.id, trim(r.sububicacion),
                (select coalesce(max(orden), 0) + 10 from public.inventario_sububicaciones where ubicacion_id = v_ubic.id),
                p_operador_id, p_operador_id)
        returning id into v_sub_id;
        v_subs := v_subs + 1;
      end if;

      -- Ítem: código de la planilla o próximo correlativo de la ubicación
      v_codigo := nullif(upper(trim(coalesce(r.codigo, ''))), '');
      v_num := null;
      if v_codigo is null then
        select * into v_corr from public.inventario_siguiente_correlativo(v_ubic.id);
        v_num := v_corr.numero;
        v_codigo := v_corr.codigo;
      end if;
      insert into public.inventario_cuartel
        (codigo_qr, nombre, categoria, ubicacion, ubicacion_id, sububicacion_id, numero_correlativo, cantidad,
         numero_serie, creado_por_id, modificado_por_id)
      values (v_codigo, trim(r.nombre), r.categoria, '-', v_ubic.id, v_sub_id, v_num, coalesce(r.cantidad, 1),
              nullif(trim(coalesce(r.numero_serie, '')), ''), p_operador_id, p_operador_id);
      v_items := v_items + 1;
    end loop;

    v_fila := null;
    insert into public.inventario_importaciones
      (operador_id, archivo, huella_archivo, filas, ubicaciones_creadas, sububicaciones_creadas, items_creados)
    values (p_operador_id, left(trim(p_archivo), 255), nullif(trim(coalesce(p_huella_archivo, '')), ''),
            jsonb_array_length(p_filas), v_ubics, v_subs, v_items)
    returning id into v_imp;
  exception
    when unique_violation or check_violation or not_null_violation or foreign_key_violation
         or string_data_right_truncation or invalid_text_representation then
      return jsonb_build_object('ok', false, 'motivo', 'FILA_INVALIDA', 'fila', v_fila, 'detalle', sqlerrm);
  end;

  return jsonb_build_object('ok', true, 'importacion_id', v_imp, 'ubicaciones_creadas', v_ubics,
                            'sububicaciones_creadas', v_subs, 'items_creados', v_items);
end
$$;

-- -----------------------------------------------------------------------------
-- Permisos
-- -----------------------------------------------------------------------------
alter table public.inventario_importaciones enable row level security;
revoke all on public.inventario_importaciones from anon, authenticated, service_role;
grant select on public.inventario_importaciones to service_role;

revoke all on function public.inventario_codigo_ubicacion_libre(text) from public, anon, authenticated;
revoke all on function public.rpc_inventario_importar(integer, jsonb, jsonb, text, text) from public, anon, authenticated;
grant execute on function public.rpc_inventario_importar(integer, jsonb, jsonb, text, text) to service_role;

-- Auxiliares SECURITY DEFINER que no deben llamarse por la API (los triggers
-- no requieren EXECUTE al dispararse; las RPC que los usan son del dueño).
revoke all on function public.huella_inventario_control(uuid) from public, anon, authenticated;
revoke all on function public.huella_mantenimiento_registro(uuid) from public, anon, authenticated;
revoke all on function public.tg_firma_registro() from public, anon, authenticated;
revoke all on function public.tg_inventario_auditar() from public, anon, authenticated;

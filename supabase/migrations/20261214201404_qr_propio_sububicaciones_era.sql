-- =============================================================================
-- Código QR PROPIO para cajones / sub-ubicaciones y apertura directa de
-- cilindros ERA por QR o N° de serie.
--
-- SUB-UBICACIONES: nueva columna `codigo` (único entre TODAS, también las dadas
-- de baja: un código nunca se reutiliza) con el formato <UNIDAD>-S<nn>
-- ("A1-S01", "M250-S03"). Lo asigna la base (trigger) al crear la sub-ubicación
-- desde la UI (rpc_inventario_sububicacion_guardar) o desde el importador de
-- Excel, sin que nadie lo escriba: el próximo número libre de la unidad,
-- salteando cualquier código ya usado por un ítem, una ubicación u otra
-- sub-ubicación. Es INMUTABLE (renombrar el cajón no cambia su QR) y las
-- existentes se completan en esta migración. Un ítem no puede tomar el código
-- de un cajón (trigger en inventario_cuartel → unique_violation, que los RPC
-- ya informan como CODIGO_QR_DUPLICADO).
--
-- ESCANEAR (fs_panel_qr, página móvil y escritorio):
--   ítem / vehículo / cilindro ERA por su código  → su ficha (como antes)
--   cajón (A1-S01)                                → tipo SUBUBICACION: el cajón,
--        sus ítems con su última novedad y el control de su unidad
--   ubicación sin vehículo (DEP)                  → tipo UBICACION (como antes)
--   N° de serie de un cilindro ERA                → la ficha del cilindro
--        (se compara sin espacios, guiones ni barras: fs_clave_serie)
--
-- fs_control_planilla agrega sububicacion_id / sububicacion_codigo a cada grupo
-- (la página móvil empieza el control por el cajón escaneado).
--
-- También: fs_normalizar_unidad redefinida con escapes \u (idéntica en efecto;
-- el texto aplicado en producción había perdido el espacio duro U+00A0).
-- =============================================================================

create or replace function public.fs_normalizar_unidad(p_texto text)
returns text
language sql
immutable
as $$
  select lower(regexp_replace(regexp_replace(
           trim(translate(coalesce(p_texto, ''),
                          U&'\2010\2011\2012\2013\2014\2015\2212\00A0', '------- ')),
           '\s*-\s*', '-', 'g'), '\s+', ' ', 'g'))
$$;

-- -----------------------------------------------------------------------------
-- Código propio de las sub-ubicaciones
-- -----------------------------------------------------------------------------
alter table public.inventario_sububicaciones
  add column codigo varchar(40) check (codigo ~ '^[A-Z0-9][A-Z0-9.-]{1,39}$');
create unique index inventario_sububicaciones_codigo_uq on public.inventario_sububicaciones (codigo);

-- ¿El código ya lo usa un ítem, una ubicación o un cajón?
create or replace function public.fs_codigo_qr_ocupado(p_codigo text)
returns boolean
language sql
stable
security definer
set search_path = public
as $$
  select exists (select 1 from public.inventario_cuartel where codigo_qr = p_codigo)
      or exists (select 1 from public.inventario_ubicaciones where codigo = p_codigo)
      or exists (select 1 from public.inventario_sububicaciones where codigo = p_codigo)
$$;

-- Próximo código libre de cajón de una unidad: <UNIDAD>-S<nn>. Nunca reutiliza
-- uno ya emitido (cuenta también los dados de baja). Serializado por unidad.
create or replace function public.fs_codigo_sububicacion_libre(p_ubicacion_id uuid)
returns text
language plpgsql
volatile
security definer
set search_path = public
as $$
declare
  v_prefijo text;
  v_n       integer;
  v_codigo  text;
begin
  select codigo into v_prefijo from public.inventario_ubicaciones where id = p_ubicacion_id;
  if v_prefijo is null then
    raise exception 'ubicación % inexistente', p_ubicacion_id using errcode = 'foreign_key_violation';
  end if;
  perform pg_advisory_xact_lock(hashtext('fs_sububicacion_codigo:' || p_ubicacion_id::text));
  select coalesce(max(substring(codigo from '-S([0-9]+)$')::integer), 0) into v_n
    from public.inventario_sububicaciones
   where codigo like v_prefijo || '-S%';
  loop
    v_n := v_n + 1;
    v_codigo := v_prefijo || '-S' || lpad(v_n::text, 2, '0');
    exit when not public.fs_codigo_qr_ocupado(v_codigo);
  end loop;
  return v_codigo;
end
$$;

create or replace function public.tg_sububicacion_codigo()
returns trigger
language plpgsql
security definer
set search_path = public
as $$
begin
  if tg_op = 'INSERT' then
    if new.codigo is null then
      new.codigo := public.fs_codigo_sububicacion_libre(new.ubicacion_id);
    elsif public.fs_codigo_qr_ocupado(new.codigo) then
      raise exception 'el código % ya está en uso', new.codigo using errcode = 'unique_violation';
    end if;
  elsif old.codigo is not null and new.codigo is distinct from old.codigo then
    raise exception 'el código QR de una sub-ubicación no se puede cambiar (%)', old.codigo
      using errcode = 'check_violation';
  elsif old.codigo is null and new.codigo is null then
    new.codigo := public.fs_codigo_sububicacion_libre(new.ubicacion_id);
  end if;
  return new;
end
$$;
create trigger inventario_sububicaciones_codigo before insert or update on public.inventario_sububicaciones
  for each row execute function public.tg_sububicacion_codigo();

-- Las existentes: en orden (unidad, orden, alta), una por una para que cada
-- una vea el número que tomó la anterior.
do $$
declare r record;
begin
  for r in select s.id from public.inventario_sububicaciones s
             join public.inventario_ubicaciones u on u.id = s.ubicacion_id
            where s.codigo is null
            order by u.codigo, s.orden, s.created_at, s.id
  loop
    update public.inventario_sububicaciones set codigo = null where id = r.id;   -- el trigger lo asigna
  end loop;
end $$;
alter table public.inventario_sububicaciones alter column codigo set not null;

-- Un ítem no puede tomar el código de un cajón (los RPC lo informan como CODIGO_QR_DUPLICADO).
create or replace function public.tg_item_codigo_no_es_cajon()
returns trigger
language plpgsql
security definer
set search_path = public
as $$
begin
  if exists (select 1 from public.inventario_sububicaciones where codigo = new.codigo_qr) then
    raise exception 'el código % es de un cajón / sub-ubicación', new.codigo_qr using errcode = 'unique_violation';
  end if;
  return new;
end
$$;
create trigger inventario_cuartel_codigo_no_es_cajon before insert or update of codigo_qr on public.inventario_cuartel
  for each row execute function public.tg_item_codigo_no_es_cajon();

-- -----------------------------------------------------------------------------
-- Cilindros ERA por N° de serie
-- -----------------------------------------------------------------------------
create or replace function public.fs_clave_serie(p_texto text)
returns text
language sql
immutable
as $$
  select regexp_replace(upper(coalesce(p_texto, '')), '[^A-Z0-9]', '', 'g')
$$;
create index inventario_cuartel_clave_serie_idx on public.inventario_cuartel (public.fs_clave_serie(numero_serie))
  where numero_serie is not null;

-- -----------------------------------------------------------------------------
-- Panel del cajón escaneado
-- -----------------------------------------------------------------------------
create or replace function public.fs_panel_sububicacion(p_sub public.inventario_sububicaciones)
returns jsonb
language sql
stable
security definer
set search_path = public
as $$
  select case
    when not p_sub.activo then
      jsonb_build_object('ok', false, 'motivo', 'DADO_DE_BAJA', 'codigo', p_sub.codigo, 'nombre', p_sub.nombre,
                         'motivo_baja', p_sub.motivo_baja)
    when u.id is null or not u.activo then
      jsonb_build_object('ok', false, 'motivo', 'DADO_DE_BAJA', 'codigo', p_sub.codigo, 'nombre', p_sub.nombre,
                         'motivo_baja', 'La unidad del cajón está dada de baja.')
    else jsonb_build_object(
      'ok', true, 'tipo', 'SUBUBICACION',
      'sububicacion', jsonb_build_object('id', p_sub.id, 'codigo', p_sub.codigo, 'nombre', p_sub.nombre),
      'ubicacion', jsonb_build_object('id', u.id, 'codigo', u.codigo, 'nombre', u.nombre, 'tipo', u.tipo),
      'items', coalesce((
        select jsonb_agg(jsonb_build_object(
                 'item_id', e.item_id, 'codigo_qr', e.codigo_qr, 'nombre', e.nombre, 'cantidad', e.cantidad,
                 'estado_item', e.estado, 'ultimo_estado', n.estado, 'ultima_observacion', n.observacion)
                 order by e.numero_correlativo nulls last, e.nombre)
          from public.vw_inventario_control_items_esperados e
          left join public.vw_inventario_novedades n on n.item_id = e.item_id
         where e.sububicacion_id = p_sub.id), '[]'::jsonb),
      'control', (select to_jsonb(c) from public.vw_inventario_control_estado c where c.ubicacion_id = u.id))
  end
  from (select 1) uno
  left join public.inventario_ubicaciones u on u.id = p_sub.ubicacion_id
$$;

-- -----------------------------------------------------------------------------
-- Panel por QR: + cajones y N° de serie ERA
-- -----------------------------------------------------------------------------
create or replace function public.fs_panel_qr(p_codigo text)
returns jsonb
language plpgsql
stable
security definer
set search_path = public
as $$
declare
  v_codigo text := upper(trim(coalesce(p_codigo, '')));
  v_item   public.inventario_cuartel;
  v_ubic   public.inventario_ubicaciones;
  v_sub    public.inventario_sububicaciones;
  v_tipo   text;
  v_res    jsonb;
  v_por    text := 'CODIGO';
begin
  -- Orden de resolución: ítem (A1-07, ERA-001, vehículo A1) > cajón (A1-S01)
  -- > ubicación sin vehículo (DEP) > N° de serie de un cilindro ERA.
  select * into v_item from public.inventario_cuartel where codigo_qr = v_codigo;
  if not found then
    select * into v_sub from public.inventario_sububicaciones where codigo = v_codigo;
    if found then
      return public.fs_panel_sububicacion(v_sub);
    end if;
    -- ¿Es el código de una ubicación sin vehículo (depósito)?
    select * into v_ubic from public.inventario_ubicaciones where codigo = v_codigo and activo;
    if found then
      return jsonb_build_object(
        'ok', true, 'tipo', 'UBICACION',
        'ubicacion', jsonb_build_object('id', v_ubic.id, 'codigo', v_ubic.codigo, 'nombre', v_ubic.nombre, 'tipo', v_ubic.tipo),
        'control', (select to_jsonb(e) from public.vw_inventario_control_estado e where e.ubicacion_id = v_ubic.id));
    end if;
    -- ¿Es el N° de serie de un cilindro ERA? (sin espacios / guiones / barras)
    select i.* into v_item
      from public.inventario_cuartel i
      join public.era_cilindros c on c.item_id = i.id
     where public.fs_clave_serie(i.numero_serie) = public.fs_clave_serie(v_codigo)
       and public.fs_clave_serie(v_codigo) <> ''
     order by i.activo desc, i.updated_at desc
     limit 1;
    if not found then
      return jsonb_build_object('ok', false, 'motivo', 'CODIGO_DESCONOCIDO', 'codigo', v_codigo);
    end if;
    v_por := 'SERIE';
  end if;
  if not v_item.activo then
    return jsonb_build_object('ok', false, 'motivo', 'DADO_DE_BAJA', 'codigo', v_codigo, 'nombre', v_item.nombre,
                              'motivo_baja', v_item.motivo_baja);
  end if;

  v_tipo := case when exists (select 1 from public.era_cilindros where item_id = v_item.id) then 'ERA'
                 when v_item.numero_correlativo = 0 then 'MOVIL'
                 else 'ITEM' end;

  v_res := jsonb_build_object(
    'ok', true, 'tipo', v_tipo, 'resuelto_por', v_por,
    'item', jsonb_build_object('id', v_item.id, 'codigo_qr', v_item.codigo_qr, 'nombre', v_item.nombre,
                               'categoria', v_item.categoria, 'estado', v_item.estado, 'ubicacion', v_item.ubicacion,
                               'ubicacion_id', v_item.ubicacion_id, 'marca_modelo', v_item.marca_modelo,
                               'numero_serie', v_item.numero_serie, 'cantidad', v_item.cantidad,
                               'motivo_estado', v_item.motivo_estado),
    'evaluacion', public.mantenimiento_get_estado_general(v_item.id),
    'tareas', coalesce((
      select jsonb_agg(jsonb_build_object(
               'tarea_id', t.tarea_id, 'frecuencia', t.frecuencia, 'titulo', t.titulo, 'descripcion', t.descripcion,
               'critica', t.critica, 'estado_tarea', t.estado_tarea, 'semaforo', t.semaforo,
               'dias_transcurridos', t.dias_transcurridos, 'ultima_fecha', t.ultima_fecha,
               'ultimo_responsable', t.ultimo_responsable, 'ultimo_estado', t.ultimo_estado,
               'ultima_observacion', t.ultima_observacion, 'vence_at', t.vence_at)
             order by public.fs_orden_frecuencia(t.frecuencia), t.orden, t.titulo)
        from public.vw_mantenimiento_tareas_item t where t.item_id = v_item.id), '[]'::jsonb),
    'frecuencias', coalesce((
      select jsonb_agg(jsonb_build_object('frecuencia', frecuencia, 'semaforo', semaforo, 'tareas', n,
                                          'ultima_revision', ultima) order by public.fs_orden_frecuencia(frecuencia))
        from (select frecuencia, count(*) as n, max(ultima_fecha) as ultima,
                     case when bool_or(semaforo = 'ROJO') then 'ROJO'
                          when bool_or(semaforo = 'AMARILLO') then 'AMARILLO' else 'VERDE' end as semaforo
                from public.vw_mantenimiento_tareas_item where item_id = v_item.id group by frecuencia) f), '[]'::jsonb),
    'preventivos', coalesce((
      select jsonb_agg(to_jsonb(p) - 'item_id' order by p.orden, p.titulo)
        from public.vw_mantenimiento_preventivos_item p where p.item_id = v_item.id), '[]'::jsonb),
    'lecturas', coalesce((
      select jsonb_agg(jsonb_build_object('medidor', l.medidor, 'valor', l.valor, 'fecha_hora', l.fecha_hora,
                                          'responsable', l.responsable) order by l.medidor)
        from public.vw_mantenimiento_lecturas_actuales l where l.item_id = v_item.id), '[]'::jsonb));

  if v_tipo = 'MOVIL' then
    v_res := v_res || jsonb_build_object(
      'control', (select to_jsonb(e) from public.vw_inventario_control_estado e where e.ubicacion_id = v_item.ubicacion_id));
  elsif v_tipo = 'ERA' then
    v_res := v_res || jsonb_build_object(
      'era', (select to_jsonb(c) from public.vw_era_cilindros c where c.item_id = v_item.id),
      'recargas', coalesce((
        select jsonb_agg(jsonb_build_object('fecha_hora', r.fecha_hora, 'presion_inicial', r.presion_inicial,
                                            'presion_final', r.presion_final, 'unidad', r.unidad_presion,
                                            'porcentaje_carga', r.porcentaje_carga, 'resultado', r.resultado,
                                            'responsable', r.firma_nombre, 'legajo', r.firma_legajo)
                         order by r.fecha_hora desc)
          from (select * from public.era_recargas x where x.item_id = v_item.id
                 order by x.fecha_hora desc limit 5) r), '[]'::jsonb));
  end if;
  return v_res;
end
$$;

-- Planilla de control: cada grupo lleva el id y el código de su cajón.
create or replace function public.fs_control_planilla(p_ubicacion_id uuid)
returns jsonb
language sql
stable
security definer
set search_path = public
as $$
  select case when u.id is null then jsonb_build_object('ok', false, 'motivo', 'UBICACION_INEXISTENTE')
  else jsonb_build_object(
    'ok', true,
    'ubicacion', jsonb_build_object('id', u.id, 'codigo', u.codigo, 'nombre', u.nombre,
                                    'frecuencia_control', u.frecuencia_control),
    'estado', (select to_jsonb(e) from public.vw_inventario_control_estado e where e.ubicacion_id = u.id),
    'grupos', coalesce((
      select jsonb_agg(jsonb_build_object('sububicacion', coalesce(g.sububicacion, 'General'),
                                          'sububicacion_id', g.sububicacion_id,
                                          'sububicacion_codigo', g.sububicacion_codigo, 'items', g.items)
                       order by g.sububicacion_orden, g.sububicacion nulls first)
        from (select e.sububicacion_id, e.sububicacion, e.sububicacion_orden, s.codigo as sububicacion_codigo,
                     jsonb_agg(jsonb_build_object(
                       'item_id', e.item_id, 'codigo_qr', e.codigo_qr, 'nombre', e.nombre, 'cantidad', e.cantidad,
                       'estado_item', e.estado, 'ultimo_estado', n.estado, 'ultima_observacion', n.observacion)
                       order by e.numero_correlativo nulls last, e.nombre) as items
                from public.vw_inventario_control_items_esperados e
                left join public.inventario_sububicaciones s on s.id = e.sububicacion_id
                left join public.vw_inventario_novedades n on n.item_id = e.item_id
               where e.ubicacion_id = u.id
               group by e.sububicacion_id, e.sububicacion, e.sububicacion_orden, s.codigo) g), '[]'::jsonb))
  end
  from (select 1) uno
  left join public.inventario_ubicaciones u on u.id = p_ubicacion_id and u.activo
$$;

-- -----------------------------------------------------------------------------
-- Permisos: solo service_role (Edge Function fs-movil y escritorio)
-- -----------------------------------------------------------------------------
revoke all on function public.fs_codigo_qr_ocupado(text) from public, anon, authenticated;
revoke all on function public.fs_codigo_sububicacion_libre(uuid) from public, anon, authenticated, service_role;
revoke all on function public.tg_sububicacion_codigo() from public, anon, authenticated;
revoke all on function public.tg_item_codigo_no_es_cajon() from public, anon, authenticated;
revoke all on function public.fs_panel_sububicacion(public.inventario_sububicaciones) from public, anon, authenticated;
revoke all on function public.fs_panel_qr(text) from public, anon, authenticated;
revoke all on function public.fs_control_planilla(uuid) from public, anon, authenticated;
grant execute on function public.fs_codigo_qr_ocupado(text) to service_role;
grant execute on function public.fs_panel_qr(text) to service_role;
grant execute on function public.fs_control_planilla(uuid) to service_role;

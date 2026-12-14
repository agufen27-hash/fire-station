-- =============================================================================
-- Mantenimiento: tareas por UNIDAD importadas / actualizadas desde CSV
-- (formato Tareas_Mantenimiento_FireStation.csv, 12 columnas). Solo ADMIN.
--
-- UNIDAD = una ubicación ACTIVA del inventario (inventario_ubicaciones: "MAN
-- TGM-250", "Cuartel Central – Depósito"...). Se compara por nombre
-- normalizado (fs_normalizar_unidad: minúsculas, guiones largos = "-",
-- espacios colapsados) o por su código (M250). Una unidad inexistente o dada
-- de baja rechaza la importación entera e informa las unidades vigentes.
--
-- A QUÉ ÍTEM SE APLICA una tarea de unidad: al ACTIVO RAÍZ de la ubicación
-- (correlativo 0, mismo código QR que la ubicación): el VEHICULO de un móvil.
-- Un depósito / cuartel no tenía activo raíz: la importación lo crea (categoría
-- OTRO, nombre = la ubicación) para que sus tareas entren al semáforo. Queda en
-- inventario_auditoria como cualquier alta.
--
-- MAPEO de cada fila:
--   Semanal / Mensual / Diaria  -> mantenimiento_tareas (checklist de la
--        cadencia). Umbrales PROPIOS de la tarea: amarillo desde el día
--        (plazo - amarillo), rojo desde el día plazo + 1. Plazo 7 / amarillo 2
--        = 🟡 5 a 7 · 🔴 8 o más (igual que la cadencia SEMANAL de fábrica).
--        Las tareas sin plazo propio siguen usando mantenimiento_frecuencias.
--   Programada – Anual / Semestral / Trimestral / 5 años / ...
--        -> mantenimiento_preventivos (cada N días = Plazo, aviso = Amarillo):
--        se registran una a una con "🔧 Registrar service" (no entran en un
--        checklist donde todas las tareas son obligatorias).
--   Prioridad Crítica -> critica = true (si falla o vence: FUERA DE SERVICIO).
--   ID -> codigo_externo (único entre tareas y preventivos ACTIVOS).
--
-- REIMPORTAR: el ID manda. Si ya existe una tarea activa con ese ID se
-- ACTUALIZA en el lugar (mismo id interno: el historial de checklists,
-- services y el semáforo siguen intactos). Si la fila cambió de tipo
-- (Mensual -> Programada o al revés) la tarea vieja se DESACTIVA (su historial
-- se conserva) y se crea la nueva. Las tareas que no vienen en el CSV no se
-- tocan (nada se borra). Todo en UNA transacción: o entra todo o nada.
--
-- AUDITORÍA: mantenimiento_importaciones (operador, archivo, SHA-256, fecha y
-- cantidades), inmutable y replicada en inventario_auditoria (🕓 Historial).
-- =============================================================================

-- -----------------------------------------------------------------------------
-- Normalización de nombres de unidad (la misma regla en Python:
-- app/services/mantenimiento_csv.py -> normalizar_unidad)
-- -----------------------------------------------------------------------------
create or replace function public.fs_normalizar_unidad(p_texto text)
returns text
language sql
immutable
as $$
  select lower(regexp_replace(regexp_replace(
           trim(translate(coalesce(p_texto, ''), E'‐‑‒–—―− ', '------- ')),
           '\s*-\s*', '-', 'g'), '\s+', ' ', 'g'))
$$;

-- -----------------------------------------------------------------------------
-- Columnas nuevas (tareas de checklist y preventivos)
-- -----------------------------------------------------------------------------
alter table public.mantenimiento_tareas
  add column ubicacion_id         uuid references public.inventario_ubicaciones(id),
  add column codigo_externo       varchar(40) check (codigo_externo ~ '^[A-Z0-9][A-Z0-9._-]{0,39}$'),
  add column prioridad            varchar(8) check (prioridad in ('CRITICA', 'ALTA', 'MEDIA')),
  add column frecuencia_etiqueta  varchar(60),
  add column plazo_dias           integer check (plazo_dias > 0),
  add column amarillo_dias        integer check (amarillo_dias >= 0),
  add column bloque               varchar(80),
  add column ubicacion_detalle    varchar(120),
  add column tiempo_estimado_min  integer check (tiempo_estimado_min >= 0),
  add column vence_desde          varchar(20) check (vence_desde in ('ULTIMA_REALIZACION', 'FECHA_CERTIFICADO')),
  add column modificado_por_id    integer references public.personal_cloud(id),
  add constraint mantenimiento_tarea_plazo_coherente
    check ((plazo_dias is null and amarillo_dias is null)
           or (plazo_dias is not null and amarillo_dias is not null and amarillo_dias < plazo_dias));
alter table public.mantenimiento_tareas drop constraint mantenimiento_tarea_alcance;
alter table public.mantenimiento_tareas
  add constraint mantenimiento_tarea_alcance check (num_nonnulls(categoria, item_id, ubicacion_id) = 1);
create unique index mantenimiento_tareas_codigo_uq on public.mantenimiento_tareas (codigo_externo) where activo;
create index mantenimiento_tareas_ubicacion_idx on public.mantenimiento_tareas (ubicacion_id) where activo;

alter table public.mantenimiento_preventivos
  add column ubicacion_id         uuid references public.inventario_ubicaciones(id),
  add column codigo_externo       varchar(40) check (codigo_externo ~ '^[A-Z0-9][A-Z0-9._-]{0,39}$'),
  add column prioridad            varchar(8) check (prioridad in ('CRITICA', 'ALTA', 'MEDIA')),
  add column frecuencia_etiqueta  varchar(60),
  add column bloque               varchar(80),
  add column ubicacion_detalle    varchar(120),
  add column tiempo_estimado_min  integer check (tiempo_estimado_min >= 0),
  add column vence_desde          varchar(20) check (vence_desde in ('ULTIMA_REALIZACION', 'FECHA_CERTIFICADO'));
alter table public.mantenimiento_preventivos drop constraint preventivo_alcance;
alter table public.mantenimiento_preventivos
  add constraint preventivo_alcance check (num_nonnulls(categoria, item_id, ubicacion_id) = 1);
create unique index mantenimiento_preventivos_codigo_uq on public.mantenimiento_preventivos (codigo_externo) where activo;
create index mantenimiento_preventivos_ubicacion_idx on public.mantenimiento_preventivos (ubicacion_id) where activo;

-- -----------------------------------------------------------------------------
-- Semáforo con umbrales explícitos (los de la tarea o los de la cadencia)
-- -----------------------------------------------------------------------------
create or replace function public.fs_estado_por_umbrales(p_dias integer, p_nunca_hecha boolean,
                                                        p_amarillo_desde integer, p_rojo_desde integer)
returns text
language sql
immutable
as $$
  select case
           when p_dias >= p_rojo_desde then 'VENCIDA'
           when p_nunca_hecha then 'PENDIENTE'
           when p_dias >= p_amarillo_desde then 'POR_VENCER'
           else 'AL_DIA' end
$$;

-- Tareas por ítem: + alcance por unidad (activo raíz) y umbrales propios.
-- Mismas columnas y orden que antes; las nuevas van al final.
create or replace view public.vw_mantenimiento_tareas_item
with (security_invoker = true) as
select
  i.id                                   as item_id,
  t.id                                   as tarea_id,
  t.frecuencia,
  t.titulo,
  t.descripcion,
  t.critica,
  t.orden,
  (t.item_id is not null or t.ubicacion_id is not null) as especifica_del_item,
  u.estado                               as ultimo_estado,
  u.fecha_hora                           as ultima_fecha,
  u.responsable                          as ultimo_responsable,
  u.observacion                          as ultima_observacion,
  ((public.fs_fecha_cuartel(b.base) + um.rojo_desde)::timestamp at time zone 'America/Argentina/Cordoba')
                                         as vence_at,
  e.estado_tarea,
  public.fs_dias_desde(b.base)           as dias_transcurridos,
  public.fs_semaforo(e.estado_tarea)     as semaforo,
  t.codigo_externo,
  t.prioridad,
  t.bloque,
  t.ubicacion_detalle,
  t.tiempo_estimado_min,
  t.vence_desde,
  t.plazo_dias,
  t.amarillo_dias
from public.inventario_cuartel i
join public.mantenimiento_tareas t
  on t.activo and (t.item_id = i.id
                   or (t.item_id is null and t.categoria = i.categoria)
                   or (t.ubicacion_id is not null and t.ubicacion_id = i.ubicacion_id and i.numero_correlativo = 0))
left join public.mantenimiento_frecuencias f on f.frecuencia = t.frecuencia
cross join lateral (
  select coalesce(t.plazo_dias - t.amarillo_dias, f.amarillo_desde_dias) as amarillo_desde,
         coalesce(t.plazo_dias + 1, f.rojo_desde_dias)                  as rojo_desde
) um
left join lateral (
  select rt.estado, r.fecha_hora, public.nombre_legible(pc.nombre_completo) as responsable, rt.observacion
    from public.mantenimiento_registro_tareas rt
    join public.mantenimiento_registros r on r.id = rt.registro_id
    left join public.personal_cloud pc on pc.id = r.responsable_id
   where rt.tarea_id = t.id and r.item_id = i.id
   order by r.fecha_hora desc
   limit 1
) u on true
cross join lateral (select coalesce(u.fecha_hora, greatest(i.fecha_alta, t.created_at)) as base) b
cross join lateral (
  select case when u.estado = 'FALLA' then 'FALLA'
              else public.fs_estado_por_umbrales(public.fs_dias_desde(b.base), u.fecha_hora is null,
                                                 um.amarillo_desde, um.rojo_desde) end as estado_tarea
) e
where i.activo and um.rojo_desde is not null;

-- Preventivos por ítem: + alcance por unidad. Mismas columnas y orden; nuevas al final.
create or replace view public.vw_mantenimiento_preventivos_item
with (security_invoker = true) as
select x.item_id, x.preventivo_id, x.titulo, x.descripcion, x.medidor, x.intervalo, x.aviso_antes,
       x.intervalo_dias, x.aviso_dias, x.critica, x.orden, x.especifico_del_item, x.lectura_actual,
       x.lectura_fecha, x.ultima_fecha, x.ultimo_valor, x.ultimo_responsable, x.proximo_valor, x.restante,
       x.proxima_fecha, x.dias_restantes,
       case
         when x.ultima_fecha is null then 'PENDIENTE'
         when x.restante <= 0 or x.dias_restantes <= 0 then 'VENCIDA'
         when x.restante <= x.aviso_antes or x.dias_restantes <= x.aviso_dias then 'POR_VENCER'
         else 'AL_DIA' end as estado,
       public.fs_semaforo(case
         when x.ultima_fecha is null then 'PENDIENTE'
         when x.restante <= 0 or x.dias_restantes <= 0 then 'VENCIDA'
         when x.restante <= x.aviso_antes or x.dias_restantes <= x.aviso_dias then 'POR_VENCER'
         else 'AL_DIA' end) as semaforo,
       x.codigo_externo, x.prioridad, x.frecuencia_etiqueta, x.bloque, x.ubicacion_detalle,
       x.tiempo_estimado_min, x.vence_desde
from (
  select i.id as item_id, p.id as preventivo_id, p.titulo, p.descripcion, p.medidor, p.intervalo, p.aviso_antes,
         p.intervalo_dias, p.aviso_dias, p.critica, p.orden,
         (p.item_id is not null or p.ubicacion_id is not null) as especifico_del_item,
         l.valor as lectura_actual, l.fecha_hora as lectura_fecha,
         e.fecha_hora as ultima_fecha, e.valor_medidor as ultimo_valor, e.firma_nombre as ultimo_responsable,
         e.valor_medidor + p.intervalo as proximo_valor,
         e.valor_medidor + p.intervalo - l.valor as restante,
         public.fs_fecha_cuartel(e.fecha_hora) + p.intervalo_dias as proxima_fecha,
         public.fs_fecha_cuartel(e.fecha_hora) + p.intervalo_dias - public.fs_fecha_cuartel(now()) as dias_restantes,
         p.codigo_externo, p.prioridad, p.frecuencia_etiqueta, p.bloque, p.ubicacion_detalle,
         p.tiempo_estimado_min, p.vence_desde
    from public.inventario_cuartel i
    join public.mantenimiento_preventivos p
      on p.activo and (p.item_id = i.id
                       or (p.item_id is null and p.categoria = i.categoria)
                       or (p.ubicacion_id is not null and p.ubicacion_id = i.ubicacion_id and i.numero_correlativo = 0))
    left join public.vw_mantenimiento_lecturas_actuales l on l.item_id = i.id and l.medidor = p.medidor
    left join lateral (
      select pe.fecha_hora, pe.valor_medidor, pe.firma_nombre
        from public.mantenimiento_preventivo_ejecuciones pe
       where pe.preventivo_id = p.id and pe.item_id = i.id
       order by pe.fecha_hora desc, pe.registrado_at desc
       limit 1
    ) e on true
   where i.activo
) x;

-- Plantillas: mismas columnas (explícitas: t.* no se puede ampliar) + las nuevas.
create or replace view public.vw_mantenimiento_tareas
with (security_invoker = true) as
select t.id, t.titulo, t.descripcion, t.frecuencia, t.critica, t.categoria, t.item_id, t.orden, t.activo,
       t.created_at, t.updated_at, t.creado_por_id,
       i.nombre as item_nombre, i.codigo_qr as item_codigo_qr,
       t.ubicacion_id, ub.nombre as ubicacion_nombre, t.codigo_externo, t.prioridad, t.frecuencia_etiqueta,
       t.plazo_dias, t.amarillo_dias, t.bloque, t.ubicacion_detalle, t.tiempo_estimado_min, t.vence_desde
from public.mantenimiento_tareas t
left join public.inventario_cuartel i on i.id = t.item_id
left join public.inventario_ubicaciones ub on ub.id = t.ubicacion_id;

-- -----------------------------------------------------------------------------
-- ABM manual: el alcance puede ser también una unidad (ubicacion_id)
-- -----------------------------------------------------------------------------
create or replace function public.rpc_mantenimiento_tarea_guardar(p_operador_id integer, p_id uuid, p_datos jsonb)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_motivo text := public.inventario_operador_motivo(p_operador_id);
  v_item   uuid := nullif(p_datos->>'item_id', '')::uuid;
  v_cat    text := nullif(p_datos->>'categoria', '');
  v_ubic   uuid := nullif(p_datos->>'ubicacion_id', '')::uuid;
  v_fila   public.mantenimiento_tareas;
begin
  if v_motivo is not null then
    return jsonb_build_object('ok', false, 'motivo', v_motivo);
  end if;
  if length(trim(coalesce(p_datos->>'titulo', ''))) = 0 or coalesce(p_datos->>'frecuencia', '') = '' then
    return jsonb_build_object('ok', false, 'motivo', 'DATOS_INCOMPLETOS');
  end if;
  if num_nonnulls(v_item, v_cat, v_ubic) <> 1 then
    return jsonb_build_object('ok', false, 'motivo', 'ALCANCE_INVALIDO');
  end if;
  if v_item is not null and not exists (select 1 from public.inventario_cuartel where id = v_item and activo) then
    return jsonb_build_object('ok', false, 'motivo', 'ITEM_INEXISTENTE_O_DADO_DE_BAJA');
  end if;
  if v_ubic is not null and not exists (select 1 from public.inventario_ubicaciones where id = v_ubic and activo) then
    return jsonb_build_object('ok', false, 'motivo', 'UNIDAD_INEXISTENTE');
  end if;

  if p_id is null then
    insert into public.mantenimiento_tareas
      (titulo, descripcion, frecuencia, critica, categoria, item_id, ubicacion_id, orden, creado_por_id,
       modificado_por_id)
    values
      (trim(p_datos->>'titulo'), nullif(trim(coalesce(p_datos->>'descripcion', '')), ''),
       p_datos->>'frecuencia', coalesce((p_datos->>'critica')::boolean, false), v_cat, v_item, v_ubic,
       coalesce(nullif(p_datos->>'orden', '')::integer, 100), p_operador_id, p_operador_id)
    returning * into v_fila;
  else
    update public.mantenimiento_tareas set
      titulo = trim(p_datos->>'titulo'),
      descripcion = nullif(trim(coalesce(p_datos->>'descripcion', '')), ''),
      frecuencia = p_datos->>'frecuencia',
      critica = coalesce((p_datos->>'critica')::boolean, critica),
      categoria = v_cat, item_id = v_item, ubicacion_id = v_ubic,
      orden = coalesce(nullif(p_datos->>'orden', '')::integer, orden),
      modificado_por_id = p_operador_id
    where id = p_id and activo
    returning * into v_fila;
    if not found then
      return jsonb_build_object('ok', false, 'motivo', 'TAREA_INEXISTENTE');
    end if;
    -- La prioridad importada acompaña a la marca de crítica editada a mano.
    if v_fila.prioridad is not null and (v_fila.prioridad = 'CRITICA') <> v_fila.critica then
      update public.mantenimiento_tareas
         set prioridad = case when critica then 'CRITICA' else 'ALTA' end
       where id = v_fila.id
      returning * into v_fila;
    end if;
  end if;
  perform public.mantenimiento_evaluar_todo();
  return jsonb_build_object('ok', true, 'tarea', to_jsonb(v_fila));
exception
  when check_violation or string_data_right_truncation or invalid_text_representation then
    return jsonb_build_object('ok', false, 'motivo', 'DATOS_INVALIDOS', 'detalle', sqlerrm);
end
$$;

create or replace function public.rpc_mantenimiento_preventivo_guardar(p_operador_id integer, p_id uuid, p_datos jsonb)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_motivo text := public.inventario_operador_motivo(p_operador_id);
  v_item   uuid := nullif(p_datos->>'item_id', '')::uuid;
  v_cat    text := nullif(p_datos->>'categoria', '');
  v_ubic   uuid := nullif(p_datos->>'ubicacion_id', '')::uuid;
  v_fila   public.mantenimiento_preventivos;
begin
  if v_motivo is not null then
    return jsonb_build_object('ok', false, 'motivo', v_motivo);
  end if;
  if length(trim(coalesce(p_datos->>'titulo', ''))) = 0 then
    return jsonb_build_object('ok', false, 'motivo', 'DATOS_INCOMPLETOS');
  end if;
  if num_nonnulls(v_item, v_cat, v_ubic) <> 1 then
    return jsonb_build_object('ok', false, 'motivo', 'ALCANCE_INVALIDO');
  end if;
  if v_item is not null and not exists (select 1 from public.inventario_cuartel where id = v_item and activo) then
    return jsonb_build_object('ok', false, 'motivo', 'ITEM_INEXISTENTE_O_DADO_DE_BAJA');
  end if;
  if v_ubic is not null and not exists (select 1 from public.inventario_ubicaciones where id = v_ubic and activo) then
    return jsonb_build_object('ok', false, 'motivo', 'UNIDAD_INEXISTENTE');
  end if;
  if p_id is null then
    insert into public.mantenimiento_preventivos
      (titulo, descripcion, categoria, item_id, ubicacion_id, medidor, intervalo, aviso_antes, intervalo_dias,
       aviso_dias, critica, orden, creado_por_id, modificado_por_id)
    values
      (trim(p_datos->>'titulo'), nullif(trim(coalesce(p_datos->>'descripcion', '')), ''), v_cat, v_item, v_ubic,
       nullif(p_datos->>'medidor', ''), nullif(p_datos->>'intervalo', '')::numeric,
       coalesce(nullif(p_datos->>'aviso_antes', '')::numeric, 0),
       nullif(p_datos->>'intervalo_dias', '')::integer, coalesce(nullif(p_datos->>'aviso_dias', '')::integer, 0),
       coalesce((p_datos->>'critica')::boolean, false), coalesce(nullif(p_datos->>'orden', '')::integer, 100),
       p_operador_id, p_operador_id)
    returning * into v_fila;
  else
    update public.mantenimiento_preventivos set
      titulo = trim(p_datos->>'titulo'),
      descripcion = nullif(trim(coalesce(p_datos->>'descripcion', '')), ''),
      categoria = v_cat, item_id = v_item, ubicacion_id = v_ubic,
      medidor = nullif(p_datos->>'medidor', ''),
      intervalo = nullif(p_datos->>'intervalo', '')::numeric,
      aviso_antes = coalesce(nullif(p_datos->>'aviso_antes', '')::numeric, 0),
      intervalo_dias = nullif(p_datos->>'intervalo_dias', '')::integer,
      aviso_dias = coalesce(nullif(p_datos->>'aviso_dias', '')::integer, 0),
      critica = coalesce((p_datos->>'critica')::boolean, critica),
      orden = coalesce(nullif(p_datos->>'orden', '')::integer, orden),
      prioridad = case when prioridad is null then null
                       when coalesce((p_datos->>'critica')::boolean, critica) then 'CRITICA'
                       when prioridad = 'CRITICA' then 'ALTA' else prioridad end,
      modificado_por_id = p_operador_id
    where id = p_id and activo
    returning * into v_fila;
    if not found then
      return jsonb_build_object('ok', false, 'motivo', 'PREVENTIVO_INEXISTENTE');
    end if;
  end if;
  perform public.mantenimiento_evaluar_todo();
  return jsonb_build_object('ok', true, 'preventivo', to_jsonb(v_fila));
exception
  when check_violation or string_data_right_truncation or invalid_text_representation then
    return jsonb_build_object('ok', false, 'motivo', 'DATOS_INVALIDOS', 'detalle', sqlerrm);
end
$$;

-- -----------------------------------------------------------------------------
-- Registro de cada importación (auditoría)
-- -----------------------------------------------------------------------------
create table public.mantenimiento_importaciones (
  id                       uuid primary key default gen_random_uuid(),
  operador_id              integer not null references public.personal_cloud(id),
  archivo                  text not null check (length(trim(archivo)) between 1 and 255),
  huella_archivo           text,                    -- SHA-256 del .csv importado
  filas                    integer not null check (filas > 0),
  tareas_creadas           integer not null,
  tareas_actualizadas      integer not null,
  tareas_sin_cambios       integer not null,
  tareas_movidas           integer not null,        -- cambiaron de checklist a programada (o al revés)
  activos_unidad_creados   integer not null,
  created_at               timestamptz not null default now()
);
create index mantenimiento_importaciones_fecha_idx on public.mantenimiento_importaciones (created_at desc);
create trigger mantenimiento_importaciones_inmutable before update or delete on public.mantenimiento_importaciones
  for each row execute function public.tg_registro_inmutable();
create trigger mantenimiento_importaciones_auditar after insert on public.mantenimiento_importaciones
  for each row execute function public.tg_inventario_auditar();

-- -----------------------------------------------------------------------------
-- Filas del CSV ya resueltas (unidad -> ubicación activa)
-- p_filas: [{fila, codigo, unidad, frecuencia (DIARIA|SEMANAL|MENSUAL|PROGRAMADA),
--            frecuencia_etiqueta, plazo_dias, prioridad (CRITICA|ALTA|MEDIA), amarillo_dias,
--            bloque, ubicacion_detalle, titulo, descripcion, tiempo_estimado_min,
--            vence_desde (ULTIMA_REALIZACION|FECHA_CERTIFICADO)}]
-- -----------------------------------------------------------------------------
create or replace function public.mantenimiento_csv_filas(p_filas jsonb)
returns table (fila integer, codigo text, unidad text, ubicacion_id uuid, ubicacion_tipo text, frecuencia text,
               frecuencia_etiqueta text, plazo_dias integer, prioridad text, amarillo_dias integer, bloque text,
               ubicacion_detalle text, titulo text, descripcion text, tiempo_estimado_min integer,
               vence_desde text, destino text)
language sql
stable
security definer
set search_path = public
as $$
  select x.fila, upper(trim(coalesce(x.codigo, ''))), trim(coalesce(x.unidad, '')), u.id, u.tipo,
         upper(trim(coalesce(x.frecuencia, ''))), nullif(trim(coalesce(x.frecuencia_etiqueta, '')), ''),
         x.plazo_dias, upper(trim(coalesce(x.prioridad, ''))), x.amarillo_dias,
         nullif(trim(coalesce(x.bloque, '')), ''), nullif(trim(coalesce(x.ubicacion_detalle, '')), ''),
         trim(coalesce(x.titulo, '')), nullif(trim(coalesce(x.descripcion, '')), ''), x.tiempo_estimado_min,
         upper(trim(coalesce(x.vence_desde, ''))),
         case when upper(trim(coalesce(x.frecuencia, ''))) = 'PROGRAMADA' then 'PREVENTIVO' else 'TAREA' end
    from jsonb_to_recordset(p_filas) as x(fila integer, codigo text, unidad text, frecuencia text,
                                          frecuencia_etiqueta text, plazo_dias integer, prioridad text,
                                          amarillo_dias integer, bloque text, ubicacion_detalle text, titulo text,
                                          descripcion text, tiempo_estimado_min integer, vence_desde text)
    left join lateral (
      select ub.id, ub.tipo from public.inventario_ubicaciones ub
       where ub.activo
         and (public.fs_normalizar_unidad(ub.nombre) = public.fs_normalizar_unidad(x.unidad)
              or upper(ub.codigo) = upper(trim(coalesce(x.unidad, ''))))
       order by (public.fs_normalizar_unidad(ub.nombre) = public.fs_normalizar_unidad(x.unidad)) desc
       limit 1
    ) u on true
$$;

-- -----------------------------------------------------------------------------
-- RPC: importar / actualizar tareas desde CSV (solo ADMIN, todo o nada)
-- -----------------------------------------------------------------------------
create or replace function public.rpc_mantenimiento_importar_tareas(
  p_operador_id integer, p_filas jsonb, p_archivo text, p_huella_archivo text default null)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_motivo     text := public.inventario_operador_motivo(p_operador_id);
  v_errores    jsonb;
  v_unidades   jsonb;
  v_creadas    integer := 0;
  v_actual     integer := 0;
  v_iguales    integer := 0;
  v_movidas    integer := 0;
  v_activos    integer := 0;
  v_n          integer;
  v_imp        uuid;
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

  -- 1) Validación de TODAS las filas antes de escribir (se informan todas).
  begin
    with f as (
      select c.*, count(*) over (partition by c.codigo) as repetidos
        from public.mantenimiento_csv_filas(p_filas) c
    ), v as (
      select f.fila, f.unidad, f.ubicacion_id is null and f.unidad <> '' as unidad_invalida, case
        when f.fila is null then 'fila sin número'
        when f.codigo = '' then 'falta el ID'
        when f.codigo !~ '^[A-Z0-9][A-Z0-9._-]{0,39}$'
          then 'ID inválido (' || f.codigo || '): letras, números, guiones, puntos o guiones bajos (máx. 40)'
        when f.repetidos > 1 then 'el ID ' || f.codigo || ' está repetido en el archivo'
        when f.unidad = '' then 'falta la Unidad'
        when f.ubicacion_id is null then 'la unidad «' || f.unidad || '» no existe o no está vigente'
        when f.frecuencia not in ('DIARIA', 'SEMANAL', 'MENSUAL', 'PROGRAMADA') then 'Frecuencia inválida'
        when f.plazo_dias is null or f.plazo_dias <= 0 then 'Plazo (días) debe ser un entero positivo'
        when f.amarillo_dias is null or f.amarillo_dias < 0 then 'Amarillo (días antes) debe ser un entero >= 0'
        when f.amarillo_dias >= f.plazo_dias then 'Amarillo (días antes) debe ser menor que el Plazo (días)'
        when f.prioridad not in ('CRITICA', 'ALTA', 'MEDIA') then 'Prioridad inválida (Crítica, Alta o Media)'
        when f.titulo = '' then 'falta la Tarea'
        when length(f.titulo) > 120 then 'la Tarea supera 120 caracteres'
        when length(coalesce(f.bloque, '')) > 80 then 'el Bloque supera 80 caracteres'
        when length(coalesce(f.ubicacion_detalle, '')) > 120 then 'la Ubicación supera 120 caracteres'
        when length(coalesce(f.frecuencia_etiqueta, '')) > 60 then 'la Frecuencia supera 60 caracteres'
        when f.tiempo_estimado_min < 0 then 'Tiempo est. (min) no puede ser negativo'
        when f.vence_desde not in ('ULTIMA_REALIZACION', 'FECHA_CERTIFICADO')
          then 'Vence desde inválido (Última realización o Fecha de certificado/sello)'
        when exists (select 1 from public.inventario_cuartel ic
                      where ic.ubicacion_id = f.ubicacion_id and ic.numero_correlativo = 0 and not ic.activo)
          then 'el activo de la unidad «' || f.unidad || '» está dado de baja'
        end as detalle
        from f
    )
    select jsonb_agg(jsonb_build_object('fila', v.fila, 'detalle', v.detalle, 'unidad',
                                        case when v.unidad_invalida then v.unidad end)
                     order by v.fila nulls first)
      into v_errores
      from v where v.detalle is not null;
  exception
    when invalid_text_representation or numeric_value_out_of_range or invalid_parameter_value then
      return jsonb_build_object('ok', false, 'motivo', 'DATOS_INVALIDOS', 'detalle', sqlerrm);
  end;
  if v_errores is not null then
    select coalesce(jsonb_agg(jsonb_build_object('codigo', codigo, 'nombre', nombre) order by orden, codigo), '[]')
      into v_unidades from public.inventario_ubicaciones where activo;
    return jsonb_build_object('ok', false, 'motivo', 'FILA_INVALIDA',
                              'fila', v_errores->0->'fila', 'detalle', v_errores->0->>'detalle',
                              'errores', v_errores, 'unidades_disponibles', v_unidades);
  end if;

  -- 2) Escritura. Cualquier error deshace TODO (un solo bloque, sin subtransacciones por fila).
  begin
    perform public.fs_set_operador(p_operador_id);

    -- Activo raíz de cada unidad que no lo tenga (depósitos / cuarteles).
    insert into public.inventario_cuartel
      (codigo_qr, nombre, categoria, ubicacion, ubicacion_id, numero_correlativo, creado_por_id, modificado_por_id)
    select ub.codigo, ub.nombre, case when ub.tipo = 'MOVIL' then 'VEHICULO' else 'OTRO' end, ub.nombre, ub.id, 0,
           p_operador_id, p_operador_id
      from public.inventario_ubicaciones ub
     where ub.id in (select c.ubicacion_id from public.mantenimiento_csv_filas(p_filas) c)
       and not exists (select 1 from public.inventario_cuartel ic
                        where ic.ubicacion_id = ub.id and ic.numero_correlativo = 0);
    get diagnostics v_activos = row_count;

    -- Cambio de tipo (checklist <-> programada): la vieja se desactiva (conserva su historial).
    update public.mantenimiento_tareas t set activo = false, modificado_por_id = p_operador_id
      from public.mantenimiento_csv_filas(p_filas) c
     where t.activo and t.codigo_externo = c.codigo and c.destino = 'PREVENTIVO';
    get diagnostics v_n = row_count;
    v_movidas := v_n;
    update public.mantenimiento_preventivos p set activo = false, modificado_por_id = p_operador_id
      from public.mantenimiento_csv_filas(p_filas) c
     where p.activo and p.codigo_externo = c.codigo and c.destino = 'TAREA';
    get diagnostics v_n = row_count;
    v_movidas := v_movidas + v_n;

    -- Tareas de checklist: actualizar en el lugar (mismo id = mismo historial)...
    with c as (select * from public.mantenimiento_csv_filas(p_filas) where destino = 'TAREA'),
    act as (
      update public.mantenimiento_tareas t set
        titulo = c.titulo, descripcion = c.descripcion, frecuencia = c.frecuencia,
        critica = (c.prioridad = 'CRITICA'), categoria = null, item_id = null, ubicacion_id = c.ubicacion_id,
        orden = c.fila, prioridad = c.prioridad, frecuencia_etiqueta = c.frecuencia_etiqueta,
        plazo_dias = c.plazo_dias, amarillo_dias = c.amarillo_dias, bloque = c.bloque,
        ubicacion_detalle = c.ubicacion_detalle, tiempo_estimado_min = c.tiempo_estimado_min,
        vence_desde = c.vence_desde, modificado_por_id = p_operador_id
        from c
       where t.activo and t.codigo_externo = c.codigo
         and (t.titulo, t.descripcion, t.frecuencia, t.critica, t.categoria, t.item_id, t.ubicacion_id, t.orden,
              t.prioridad, t.frecuencia_etiqueta, t.plazo_dias, t.amarillo_dias, t.bloque, t.ubicacion_detalle,
              t.tiempo_estimado_min, t.vence_desde)
             is distinct from
             (c.titulo, c.descripcion, c.frecuencia, (c.prioridad = 'CRITICA'), null::varchar, null::uuid,
              c.ubicacion_id, c.fila, c.prioridad, c.frecuencia_etiqueta, c.plazo_dias, c.amarillo_dias, c.bloque,
              c.ubicacion_detalle, c.tiempo_estimado_min, c.vence_desde)
      returning 1
    )
    select count(*) into v_n from act;
    v_actual := v_n;
    select count(*) into v_n
      from public.mantenimiento_csv_filas(p_filas) c
      join public.mantenimiento_tareas t on t.activo and t.codigo_externo = c.codigo
     where c.destino = 'TAREA';
    v_iguales := v_n - v_actual;
    -- ...o crear.
    insert into public.mantenimiento_tareas
      (titulo, descripcion, frecuencia, critica, ubicacion_id, orden, codigo_externo, prioridad,
       frecuencia_etiqueta, plazo_dias, amarillo_dias, bloque, ubicacion_detalle, tiempo_estimado_min,
       vence_desde, creado_por_id, modificado_por_id)
    select c.titulo, c.descripcion, c.frecuencia, c.prioridad = 'CRITICA', c.ubicacion_id, c.fila, c.codigo,
           c.prioridad, c.frecuencia_etiqueta, c.plazo_dias, c.amarillo_dias, c.bloque, c.ubicacion_detalle,
           c.tiempo_estimado_min, c.vence_desde, p_operador_id, p_operador_id
      from public.mantenimiento_csv_filas(p_filas) c
     where c.destino = 'TAREA'
       and not exists (select 1 from public.mantenimiento_tareas t where t.activo and t.codigo_externo = c.codigo);
    get diagnostics v_n = row_count;
    v_creadas := v_n;

    -- Programadas (preventivos por días): igual.
    with c as (select * from public.mantenimiento_csv_filas(p_filas) where destino = 'PREVENTIVO'),
    act as (
      update public.mantenimiento_preventivos p set
        titulo = c.titulo, descripcion = c.descripcion, categoria = null, item_id = null,
        ubicacion_id = c.ubicacion_id, medidor = null, intervalo = null, aviso_antes = 0,
        intervalo_dias = c.plazo_dias, aviso_dias = c.amarillo_dias, critica = (c.prioridad = 'CRITICA'),
        orden = c.fila, prioridad = c.prioridad, frecuencia_etiqueta = c.frecuencia_etiqueta, bloque = c.bloque,
        ubicacion_detalle = c.ubicacion_detalle, tiempo_estimado_min = c.tiempo_estimado_min,
        vence_desde = c.vence_desde, modificado_por_id = p_operador_id
        from c
       where p.activo and p.codigo_externo = c.codigo
         and (p.titulo, p.descripcion, p.categoria, p.item_id, p.ubicacion_id, p.medidor, p.intervalo,
              p.aviso_antes, p.intervalo_dias, p.aviso_dias, p.critica, p.orden, p.prioridad,
              p.frecuencia_etiqueta, p.bloque, p.ubicacion_detalle, p.tiempo_estimado_min, p.vence_desde)
             is distinct from
             (c.titulo, c.descripcion, null::varchar, null::uuid, c.ubicacion_id, null::varchar, null::numeric,
              0::numeric, c.plazo_dias, c.amarillo_dias, (c.prioridad = 'CRITICA'), c.fila, c.prioridad,
              c.frecuencia_etiqueta, c.bloque, c.ubicacion_detalle, c.tiempo_estimado_min, c.vence_desde)
      returning 1
    )
    select count(*) into v_n from act;
    v_actual := v_actual + v_n;
    select count(*) - v_n into v_n
      from public.mantenimiento_csv_filas(p_filas) c
      join public.mantenimiento_preventivos p on p.activo and p.codigo_externo = c.codigo
     where c.destino = 'PREVENTIVO';
    v_iguales := v_iguales + v_n;
    insert into public.mantenimiento_preventivos
      (titulo, descripcion, ubicacion_id, intervalo_dias, aviso_dias, critica, orden, codigo_externo, prioridad,
       frecuencia_etiqueta, bloque, ubicacion_detalle, tiempo_estimado_min, vence_desde, creado_por_id,
       modificado_por_id)
    select c.titulo, c.descripcion, c.ubicacion_id, c.plazo_dias, c.amarillo_dias, c.prioridad = 'CRITICA',
           c.fila, c.codigo, c.prioridad, c.frecuencia_etiqueta, c.bloque, c.ubicacion_detalle,
           c.tiempo_estimado_min, c.vence_desde, p_operador_id, p_operador_id
      from public.mantenimiento_csv_filas(p_filas) c
     where c.destino = 'PREVENTIVO'
       and not exists (select 1 from public.mantenimiento_preventivos p
                        where p.activo and p.codigo_externo = c.codigo);
    get diagnostics v_n = row_count;
    v_creadas := v_creadas + v_n;
    -- Las movidas se cuentan aparte (no como creadas).
    v_creadas := v_creadas - v_movidas;

    insert into public.mantenimiento_importaciones
      (operador_id, archivo, huella_archivo, filas, tareas_creadas, tareas_actualizadas, tareas_sin_cambios,
       tareas_movidas, activos_unidad_creados)
    values (p_operador_id, left(trim(p_archivo), 255), nullif(trim(coalesce(p_huella_archivo, '')), ''),
            jsonb_array_length(p_filas), v_creadas, v_actual, v_iguales, v_movidas, v_activos)
    returning id into v_imp;
  exception
    when unique_violation or check_violation or not_null_violation or foreign_key_violation
         or string_data_right_truncation or invalid_text_representation then
      return jsonb_build_object('ok', false, 'motivo', 'DATOS_INVALIDOS', 'detalle', sqlerrm);
  end;

  perform public.mantenimiento_evaluar_todo();
  return jsonb_build_object('ok', true, 'importacion_id', v_imp, 'filas', jsonb_array_length(p_filas),
                            'creadas', v_creadas, 'actualizadas', v_actual, 'sin_cambios', v_iguales,
                            'movidas', v_movidas, 'activos_unidad_creados', v_activos);
end
$$;

-- -----------------------------------------------------------------------------
-- Permisos
-- -----------------------------------------------------------------------------
alter table public.mantenimiento_importaciones enable row level security;
revoke all on public.mantenimiento_importaciones from anon, authenticated, service_role;
grant select on public.mantenimiento_importaciones to service_role;
grant select on public.vw_mantenimiento_tareas, public.vw_mantenimiento_tareas_item,
                public.vw_mantenimiento_preventivos_item to service_role;

revoke all on function public.mantenimiento_csv_filas(jsonb) from public, anon, authenticated, service_role;
revoke all on function public.rpc_mantenimiento_importar_tareas(integer, jsonb, text, text) from public, anon, authenticated;
grant execute on function public.rpc_mantenimiento_importar_tareas(integer, jsonb, text, text) to service_role;

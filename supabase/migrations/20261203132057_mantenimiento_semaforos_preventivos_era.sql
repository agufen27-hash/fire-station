-- =============================================================================
-- Mantenimiento operativo: semáforos, preventivos por odómetro / horas de
-- bomba, control de inventario por móvil y cilindros ERA.
--
-- SEMÁFOROS (mantenimiento_frecuencias, editable por un ADMIN). Se cuentan
-- DÍAS DE CALENDARIO en el cuartel (America/Argentina/Cordoba) desde la última
-- revisión de cada tarea:
--     DIARIA    verde 0        amarillo 1        rojo >= 2
--     SEMANAL   verde < 5      amarillo 5 a 7    rojo > 7   (>= 8)
--     MENSUAL   verde < 25     amarillo 25 a 29  rojo >= 30
--   ROJO = VENCIDA (o FALLA) · AMARILLO = POR_VENCER (o PENDIENTE: nunca hecha)
--   VERDE = AL_DIA. El motor de estado (FUERA_DE_SERVICIO / CON_OBSERVACIONES)
--   sigue igual: solo cambia cuándo una tarea pasa a VENCIDA.
--
-- PREVENTIVOS (mantenimiento_preventivos): cada N km de odómetro, N horas de
-- bomba / motor y/o cada N días ("lo que ocurra primero"). Las lecturas de
-- medidores (mantenimiento_lecturas) no pueden bajar salvo corrección de un
-- ADMIN con motivo. Un preventivo nunca ejecutado queda PENDIENTE: hay que
-- registrar el último service hecho como punto de partida.
--
-- CONTROL DE INVENTARIO (inventario_controles): el bombero recorre los ítems
-- de la ubicación (A1-01...A1-22) y marca cada uno PRESENTE / FALTANTE /
-- DAÑADO; la observación es obligatoria si no está PRESENTE. NO modifica el
-- inventario (ni cantidades ni estados): deja la novedad para el ADMIN.
--
-- CILINDROS ERA (era_cilindros = datos técnicos de un ítem del inventario de
-- categoría PROTECCION_RESPIRATORIA): presión nominal (2216 PSI por defecto,
-- o en BAR para tubos de 300 bar), prueba hidráulica, vida útil. Cada recarga
-- (era_recargas) registra presión inicial y final. No se registra la recarga
-- de un cilindro con prueba hidráulica o vida útil vencida, fuera de servicio,
-- o con presión final > 110 % de la nominal. Una PH o vida útil vencida saca
-- al cilindro de servicio en el motor.
--
-- TRAZABILIDAD de todo registro operativo: fecha/hora real (la del cliente,
-- validada) + hora de registro en el servidor, responsable con copia de su
-- legajo y nombre, método de firma (OPERADOR_ESCRITORIO o LEGAJO_PIN desde el
-- celular), IP/dispositivo, huella SHA-256 del contenido e INMUTABILIDAD (sin
-- UPDATE ni DELETE). fs_verificar_huella(tipo, id) recalcula la huella.
-- =============================================================================

-- -----------------------------------------------------------------------------
-- Firma: copia de legajo / nombre y hora de servidor en cada registro firmado
-- -----------------------------------------------------------------------------
create or replace function public.tg_firma_registro()
returns trigger
language plpgsql
security definer
set search_path = public
set timezone = 'UTC'
as $$
declare
  v_persona record;
  v_extra   jsonb;
begin
  select legajo, public.nombre_legible(nombre_completo) as nombre
    into v_persona
    from public.personal_cloud where id = (to_jsonb(new)->>'responsable_id')::integer;
  v_extra := jsonb_build_object('registrado_at', clock_timestamp(),
                                'firma_legajo', v_persona.legajo, 'firma_nombre', v_persona.nombre);
  new := jsonb_populate_record(new, to_jsonb(new) || v_extra);
  if tg_nargs > 0 and tg_argv[0] = 'con_huella' then
    new := jsonb_populate_record(new, jsonb_build_object('huella', public.fs_huella(to_jsonb(new) - 'huella')));
  end if;
  return new;
end
$$;

create or replace function public.fs_firma_texto(p_firma jsonb, p_clave text)
returns text
language sql
immutable
as $$
  select nullif(left(trim(coalesce(p_firma->>p_clave, '')), 200), '')
$$;

-- -----------------------------------------------------------------------------
-- Semáforos configurables
-- -----------------------------------------------------------------------------
create table public.mantenimiento_frecuencias (
  frecuencia           varchar(10) primary key check (frecuencia in ('DIARIA', 'SEMANAL', 'MENSUAL')),
  amarillo_desde_dias  integer not null,
  rojo_desde_dias      integer not null,
  updated_at           timestamptz not null default now(),
  modificado_por_id    integer references public.personal_cloud(id),
  constraint mantenimiento_frecuencia_umbrales check (amarillo_desde_dias >= 0 and rojo_desde_dias > amarillo_desde_dias)
);
insert into public.mantenimiento_frecuencias (frecuencia, amarillo_desde_dias, rojo_desde_dias) values
  ('DIARIA', 1, 2), ('SEMANAL', 5, 8), ('MENSUAL', 25, 30);
create trigger mantenimiento_frecuencias_updated_at before update on public.mantenimiento_frecuencias
  for each row execute function public.tg_set_updated_at();

create or replace function public.fs_dias_desde(p_momento timestamptz)
returns integer
language sql
stable
as $$
  select public.fs_fecha_cuartel(now()) - public.fs_fecha_cuartel(p_momento)
$$;

create or replace function public.fs_semaforo(p_estado text)
returns text
language sql
immutable
as $$
  select case p_estado
           when 'AL_DIA' then 'VERDE'
           when 'POR_VENCER' then 'AMARILLO'
           when 'PENDIENTE' then 'AMARILLO'
           else 'ROJO' end
$$;

-- Estado por días para una cadencia (lo usan tareas y controles de inventario).
create or replace function public.fs_estado_por_dias(p_frecuencia text, p_dias integer, p_nunca_hecha boolean)
returns text
language sql
stable
set search_path = public
as $$
  select case
           when p_dias >= f.rojo_desde_dias then 'VENCIDA'
           when p_nunca_hecha then 'PENDIENTE'
           when p_dias >= f.amarillo_desde_dias then 'POR_VENCER'
           else 'AL_DIA' end
    from public.mantenimiento_frecuencias f where f.frecuencia = p_frecuencia
$$;

-- Tareas por ítem con el semáforo nuevo (mismas columnas + dias_transcurridos y semaforo).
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
  (t.item_id is not null)                as especifica_del_item,
  u.estado                               as ultimo_estado,
  u.fecha_hora                           as ultima_fecha,
  u.responsable                          as ultimo_responsable,
  u.observacion                          as ultima_observacion,
  ((public.fs_fecha_cuartel(b.base) + f.rojo_desde_dias)::timestamp at time zone 'America/Argentina/Cordoba')
                                         as vence_at,
  case when u.estado = 'FALLA' then 'FALLA'
       else public.fs_estado_por_dias(t.frecuencia, public.fs_dias_desde(b.base), u.fecha_hora is null) end
                                         as estado_tarea,
  public.fs_dias_desde(b.base)           as dias_transcurridos,
  public.fs_semaforo(case when u.estado = 'FALLA' then 'FALLA'
       else public.fs_estado_por_dias(t.frecuencia, public.fs_dias_desde(b.base), u.fecha_hora is null) end)
                                         as semaforo
from public.inventario_cuartel i
join public.mantenimiento_tareas t
  on t.activo and (t.item_id = i.id or (t.item_id is null and t.categoria = i.categoria))
join public.mantenimiento_frecuencias f on f.frecuencia = t.frecuencia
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
where i.activo;

-- -----------------------------------------------------------------------------
-- Checklists: firma, origen MOVIL, huella e inmutabilidad
-- -----------------------------------------------------------------------------
alter table public.mantenimiento_registros drop constraint mantenimiento_registros_origen_check;
alter table public.mantenimiento_registros
  add constraint mantenimiento_registros_origen_check check (origen in ('ESCRITORIO', 'MOVIL', 'BOT', 'SQL')),
  add column registrado_at      timestamptz,
  add column firma_metodo       varchar(20),
  add column firma_legajo       varchar(20),
  add column firma_nombre       text,
  add column firma_ip           text,
  add column firma_dispositivo  text,
  add column huella             text;
create trigger mantenimiento_registros_firma before insert on public.mantenimiento_registros
  for each row execute function public.tg_firma_registro();
create trigger mantenimiento_registros_inmutable before update or delete on public.mantenimiento_registros
  for each row execute function public.tg_registro_inmutable();
create trigger mantenimiento_registro_tareas_inmutable before update or delete on public.mantenimiento_registro_tareas
  for each row execute function public.tg_registro_inmutable();

create or replace function public.huella_mantenimiento_registro(p_id uuid)
returns text
language sql
stable
security definer
set search_path = public
set timezone = 'UTC'
as $$
  select public.fs_huella(jsonb_build_object(
           'registro', to_jsonb(r) - 'huella',
           'tareas', coalesce((select jsonb_agg(to_jsonb(x) order by x.tarea_id)
                                 from public.mantenimiento_registro_tareas x where x.registro_id = r.id), '[]'::jsonb)))
    from public.mantenimiento_registros r where r.id = p_id
$$;

drop function public.rpc_mantenimiento_registrar(integer, uuid, text, jsonb, text, timestamptz, uuid);
create function public.rpc_mantenimiento_registrar(
  p_operador_id integer, p_item_id uuid, p_frecuencia text, p_respuestas jsonb, p_observaciones text,
  p_fecha_hora timestamptz default null, p_cliente_id uuid default null,
  p_origen text default 'ESCRITORIO', p_firma jsonb default null)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_esperadas  uuid[];
  v_respondidas uuid[];
  v_faltantes  integer;
  v_falla_sin_obs text;
  v_resultado  text;
  v_registro   uuid;
  v_aplicado   jsonb;
  v_previo     record;
  v_huella     text;
begin
  if p_cliente_id is not null then
    select id, resultado, huella into v_previo from public.mantenimiento_registros where cliente_id = p_cliente_id;
    if found then
      v_aplicado := public.mantenimiento_aplicar_estado(p_item_id);
      return jsonb_build_object(
        'ok', true, 'registro_id', v_previo.id, 'resultado', v_previo.resultado, 'ya_aplicado', true,
        'huella', v_previo.huella,
        'estado_general', v_aplicado->'evaluacion'->>'estado_general',
        'estado_item', v_aplicado->>'estado_nuevo', 'cambio_estado', false,
        'motivos', v_aplicado->'evaluacion'->'motivos');
    end if;
  end if;
  if p_operador_id is null then
    return jsonb_build_object('ok', false, 'motivo', 'SIN_OPERADOR');
  end if;
  if not exists (select 1 from public.personal_cloud where id = p_operador_id and activo) then
    return jsonb_build_object('ok', false, 'motivo', 'OPERADOR_DESCONOCIDO');
  end if;
  if p_frecuencia not in ('DIARIA', 'SEMANAL', 'MENSUAL') then
    return jsonb_build_object('ok', false, 'motivo', 'FRECUENCIA_INVALIDA');
  end if;
  if coalesce(p_origen, '') not in ('ESCRITORIO', 'MOVIL', 'BOT', 'SQL') then
    return jsonb_build_object('ok', false, 'motivo', 'ORIGEN_INVALIDO');
  end if;
  if not public.fecha_cliente_valida(p_fecha_hora) then
    return jsonb_build_object('ok', false, 'motivo', 'FECHA_FUERA_DE_RANGO');
  end if;
  if not exists (select 1 from public.inventario_cuartel where id = p_item_id and activo) then
    return jsonb_build_object('ok', false, 'motivo', 'ITEM_INEXISTENTE_O_DADO_DE_BAJA');
  end if;
  if jsonb_typeof(p_respuestas) is distinct from 'array' then
    return jsonb_build_object('ok', false, 'motivo', 'RESPUESTAS_INVALIDAS');
  end if;

  select array_agg(tarea_id) into v_esperadas
    from public.vw_mantenimiento_tareas_item where item_id = p_item_id and frecuencia = p_frecuencia;
  if v_esperadas is null then
    return jsonb_build_object('ok', false, 'motivo', 'SIN_TAREAS');
  end if;

  if exists (select 1 from jsonb_array_elements(p_respuestas) x
              where coalesce(x->>'estado', '') not in ('OK', 'FALLA', 'NO_APLICA')
                 or coalesce(x->>'tarea_id', '') !~ '^[0-9a-f-]{36}$') then
    return jsonb_build_object('ok', false, 'motivo', 'RESPUESTAS_INVALIDAS');
  end if;
  select coalesce(array_agg((x->>'tarea_id')::uuid), '{}'::uuid[]) into v_respondidas
    from jsonb_array_elements(p_respuestas) x;
  if (select count(*) from unnest(v_respondidas)) <> (select count(distinct u) from unnest(v_respondidas) u)
     or exists (select 1 from unnest(v_respondidas) u where u <> all (v_esperadas)) then
    return jsonb_build_object('ok', false, 'motivo', 'TAREA_AJENA');
  end if;
  select count(*) into v_faltantes from unnest(v_esperadas) e where e <> all (v_respondidas);
  if v_faltantes > 0 then
    return jsonb_build_object('ok', false, 'motivo', 'RESPUESTAS_INCOMPLETAS', 'faltantes', v_faltantes);
  end if;
  select t.titulo into v_falla_sin_obs
    from jsonb_array_elements(p_respuestas) x
    join public.mantenimiento_tareas t on t.id = (x->>'tarea_id')::uuid
   where x->>'estado' = 'FALLA' and length(trim(coalesce(x->>'observacion', ''))) = 0
   limit 1;
  if v_falla_sin_obs is not null then
    return jsonb_build_object('ok', false, 'motivo', 'FALTA_OBSERVACION_FALLA', 'tarea', v_falla_sin_obs);
  end if;

  select case
           when bool_or(t.critica and x->>'estado' = 'FALLA') then 'FALLIDO'
           when bool_or(x->>'estado' = 'FALLA') then 'CON_OBSERVACIONES'
           else 'APROBADO' end
    into v_resultado
    from jsonb_array_elements(p_respuestas) x
    join public.mantenimiento_tareas t on t.id = (x->>'tarea_id')::uuid;

  insert into public.mantenimiento_registros
    (item_id, frecuencia, responsable_id, resultado, observaciones, fecha_hora, cliente_id, origen,
     firma_metodo, firma_ip, firma_dispositivo)
  values (p_item_id, p_frecuencia, p_operador_id, v_resultado, nullif(trim(coalesce(p_observaciones, '')), ''),
          least(coalesce(p_fecha_hora, clock_timestamp()), clock_timestamp()), p_cliente_id, p_origen,
          coalesce(public.fs_firma_texto(p_firma, 'metodo'), 'OPERADOR_ESCRITORIO'),
          public.fs_firma_texto(p_firma, 'ip'), public.fs_firma_texto(p_firma, 'dispositivo'))
  returning id into v_registro;

  insert into public.mantenimiento_registro_tareas (registro_id, tarea_id, titulo, critica, estado, observacion)
  select v_registro, t.id, t.titulo, t.critica, x->>'estado', nullif(trim(coalesce(x->>'observacion', '')), '')
    from jsonb_array_elements(p_respuestas) x
    join public.mantenimiento_tareas t on t.id = (x->>'tarea_id')::uuid;

  v_huella := public.huella_mantenimiento_registro(v_registro);
  update public.mantenimiento_registros set huella = v_huella where id = v_registro;

  v_aplicado := public.mantenimiento_aplicar_estado(p_item_id);
  return jsonb_build_object(
    'ok', true, 'registro_id', v_registro, 'resultado', v_resultado, 'huella', v_huella,
    'estado_general', v_aplicado->'evaluacion'->>'estado_general',
    'estado_item', v_aplicado->>'estado_nuevo', 'cambio_estado', (v_aplicado->>'cambio')::boolean,
    'motivos', v_aplicado->'evaluacion'->'motivos');
end
$$;

-- Umbrales del semáforo (solo ADMIN). p_datos: {amarillo_desde_dias, rojo_desde_dias}
create or replace function public.rpc_mantenimiento_frecuencia_guardar(p_operador_id integer, p_frecuencia text, p_datos jsonb)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_motivo text := public.inventario_operador_motivo(p_operador_id);
  v_fila   public.mantenimiento_frecuencias;
begin
  if v_motivo is not null then
    return jsonb_build_object('ok', false, 'motivo', v_motivo);
  end if;
  update public.mantenimiento_frecuencias set
    amarillo_desde_dias = (p_datos->>'amarillo_desde_dias')::integer,
    rojo_desde_dias     = (p_datos->>'rojo_desde_dias')::integer,
    modificado_por_id   = p_operador_id
  where frecuencia = p_frecuencia
  returning * into v_fila;
  if not found then
    return jsonb_build_object('ok', false, 'motivo', 'FRECUENCIA_INVALIDA');
  end if;
  perform public.mantenimiento_evaluar_todo();
  return jsonb_build_object('ok', true, 'frecuencia', to_jsonb(v_fila));
exception
  when check_violation or invalid_text_representation or not_null_violation then
    return jsonb_build_object('ok', false, 'motivo', 'DATOS_INVALIDOS', 'detalle', sqlerrm);
end
$$;

-- -----------------------------------------------------------------------------
-- Preventivos por odómetro / horas
-- -----------------------------------------------------------------------------
create table public.mantenimiento_lecturas (
  id                 uuid primary key default gen_random_uuid(),
  item_id            uuid not null references public.inventario_cuartel(id),
  medidor            varchar(12) not null check (medidor in ('ODOMETRO_KM', 'HORAS_BOMBA', 'HORAS_MOTOR')),
  valor              numeric(12,1) not null check (valor >= 0),
  fecha_hora         timestamptz not null,
  responsable_id     integer not null references public.personal_cloud(id),
  origen             varchar(12) not null default 'ESCRITORIO' check (origen in ('ESCRITORIO', 'MOVIL', 'BOT', 'SQL')),
  es_correccion      boolean not null default false,
  motivo_correccion  text,
  registrado_at      timestamptz,
  firma_metodo       varchar(20),
  firma_legajo       varchar(20),
  firma_nombre       text,
  firma_ip           text,
  firma_dispositivo  text,
  cliente_id         uuid unique,
  huella             text,
  constraint lectura_correccion_con_motivo check (not es_correccion or length(trim(coalesce(motivo_correccion, ''))) > 0)
);
create index mantenimiento_lecturas_item_idx on public.mantenimiento_lecturas (item_id, medidor, fecha_hora desc);
create trigger mantenimiento_lecturas_firma before insert on public.mantenimiento_lecturas
  for each row execute function public.tg_firma_registro('con_huella');
create trigger mantenimiento_lecturas_inmutable before update or delete on public.mantenimiento_lecturas
  for each row execute function public.tg_registro_inmutable();

create table public.mantenimiento_preventivos (
  id              uuid primary key default gen_random_uuid(),
  titulo          text not null check (length(trim(titulo)) between 1 and 120),
  descripcion     text,
  categoria       varchar(30)
                  check (categoria in ('VEHICULO', 'HERRAMIENTA', 'PROTECCION_RESPIRATORIA', 'EPP',
                                       'COMUNICACIONES', 'RESCATE', 'MEDICO', 'OTRO')),
  item_id         uuid references public.inventario_cuartel(id),
  medidor         varchar(12) check (medidor in ('ODOMETRO_KM', 'HORAS_BOMBA', 'HORAS_MOTOR')),
  intervalo       numeric(12,1) check (intervalo > 0),
  aviso_antes     numeric(12,1) not null default 0 check (aviso_antes >= 0),
  intervalo_dias  integer check (intervalo_dias > 0),
  aviso_dias      integer not null default 0 check (aviso_dias >= 0),
  critica         boolean not null default false,
  orden           integer not null default 100,
  activo          boolean not null default true,
  created_at      timestamptz not null default now(),
  updated_at      timestamptz not null default now(),
  creado_por_id   integer references public.personal_cloud(id),
  modificado_por_id integer references public.personal_cloud(id),
  constraint preventivo_alcance check ((categoria is null) <> (item_id is null)),
  constraint preventivo_medidor_con_intervalo check ((medidor is null) = (intervalo is null)),
  constraint preventivo_algun_intervalo check (intervalo is not null or intervalo_dias is not null),
  constraint preventivo_aviso_menor check ((intervalo is null or aviso_antes < intervalo)
                                           and (intervalo_dias is null or aviso_dias < intervalo_dias))
);
create trigger mantenimiento_preventivos_updated_at before update on public.mantenimiento_preventivos
  for each row execute function public.tg_set_updated_at();

create table public.mantenimiento_preventivo_ejecuciones (
  id                 uuid primary key default gen_random_uuid(),
  preventivo_id      uuid not null references public.mantenimiento_preventivos(id),
  item_id            uuid not null references public.inventario_cuartel(id),
  titulo             text not null,                 -- copia al momento de registrar
  valor_medidor      numeric(12,1) check (valor_medidor >= 0),
  fecha_hora         timestamptz not null,
  responsable_id     integer not null references public.personal_cloud(id),
  taller             text,
  observaciones      text,
  origen             varchar(12) not null default 'ESCRITORIO' check (origen in ('ESCRITORIO', 'MOVIL', 'BOT', 'SQL')),
  registrado_at      timestamptz,
  firma_metodo       varchar(20),
  firma_legajo       varchar(20),
  firma_nombre       text,
  firma_ip           text,
  firma_dispositivo  text,
  cliente_id         uuid unique,
  huella             text
);
create index mantenimiento_prev_ejec_idx on public.mantenimiento_preventivo_ejecuciones (preventivo_id, item_id, fecha_hora desc);
create trigger mantenimiento_prev_ejec_firma before insert on public.mantenimiento_preventivo_ejecuciones
  for each row execute function public.tg_firma_registro('con_huella');
create trigger mantenimiento_prev_ejec_inmutable before update or delete on public.mantenimiento_preventivo_ejecuciones
  for each row execute function public.tg_registro_inmutable();

create view public.vw_mantenimiento_lecturas_actuales
with (security_invoker = true) as
select distinct on (l.item_id, l.medidor)
       l.item_id, l.medidor, l.valor, l.fecha_hora, l.firma_nombre as responsable
from public.mantenimiento_lecturas l
order by l.item_id, l.medidor, l.fecha_hora desc, l.registrado_at desc;

create view public.vw_mantenimiento_preventivos_item
with (security_invoker = true) as
select x.*,
       case
         when x.ultima_fecha is null then 'PENDIENTE'
         when x.restante <= 0 or x.dias_restantes <= 0 then 'VENCIDA'
         when x.restante <= x.aviso_antes or x.dias_restantes <= x.aviso_dias then 'POR_VENCER'
         else 'AL_DIA' end as estado,
       public.fs_semaforo(case
         when x.ultima_fecha is null then 'PENDIENTE'
         when x.restante <= 0 or x.dias_restantes <= 0 then 'VENCIDA'
         when x.restante <= x.aviso_antes or x.dias_restantes <= x.aviso_dias then 'POR_VENCER'
         else 'AL_DIA' end) as semaforo
from (
  select i.id as item_id, p.id as preventivo_id, p.titulo, p.descripcion, p.medidor, p.intervalo, p.aviso_antes,
         p.intervalo_dias, p.aviso_dias, p.critica, p.orden, (p.item_id is not null) as especifico_del_item,
         l.valor as lectura_actual, l.fecha_hora as lectura_fecha,
         e.fecha_hora as ultima_fecha, e.valor_medidor as ultimo_valor, e.firma_nombre as ultimo_responsable,
         e.valor_medidor + p.intervalo as proximo_valor,
         e.valor_medidor + p.intervalo - l.valor as restante,
         public.fs_fecha_cuartel(e.fecha_hora) + p.intervalo_dias as proxima_fecha,
         public.fs_fecha_cuartel(e.fecha_hora) + p.intervalo_dias - public.fs_fecha_cuartel(now()) as dias_restantes
    from public.inventario_cuartel i
    join public.mantenimiento_preventivos p
      on p.activo and (p.item_id = i.id or (p.item_id is null and p.categoria = i.categoria))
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

-- -----------------------------------------------------------------------------
-- Cilindros ERA
-- -----------------------------------------------------------------------------
create table public.era_cilindros (
  item_id                         uuid primary key references public.inventario_cuartel(id),
  presion_nominal                 numeric(7,1) not null default 2216,
  unidad_presion                  varchar(3) not null default 'PSI' check (unidad_presion in ('PSI', 'BAR')),
  capacidad_litros                numeric(5,1) check (capacidad_litros > 0),
  material                        varchar(12) check (material in ('ACERO', 'ALUMINIO', 'COMPUESTO')),
  fecha_fabricacion               date,
  ultima_prueba_hidraulica        date,
  vencimiento_prueba_hidraulica   date,
  vida_util_hasta                 date,
  updated_at                      timestamptz not null default now(),
  creado_por_id                   integer references public.personal_cloud(id),
  modificado_por_id               integer references public.personal_cloud(id),
  constraint era_presion_razonable check (
    (unidad_presion = 'PSI' and presion_nominal between 1000 and 6000)
    or (unidad_presion = 'BAR' and presion_nominal between 100 and 450)),
  constraint era_ph_coherente check (vencimiento_prueba_hidraulica is null or ultima_prueba_hidraulica is null
                                     or vencimiento_prueba_hidraulica > ultima_prueba_hidraulica)
);
create trigger era_cilindros_updated_at before update on public.era_cilindros
  for each row execute function public.tg_set_updated_at();
create trigger era_cilindros_auditar after insert or update on public.era_cilindros
  for each row execute function public.tg_inventario_auditar();
create trigger era_cilindros_sin_borrado before delete on public.era_cilindros
  for each row execute function public.tg_inventario_sin_borrado();

create table public.era_recargas (
  id                 uuid primary key default gen_random_uuid(),
  item_id            uuid not null references public.era_cilindros(item_id),
  responsable_id     integer not null references public.personal_cloud(id),
  fecha_hora         timestamptz not null,
  presion_inicial    numeric(7,1) not null check (presion_inicial >= 0),
  presion_final      numeric(7,1) not null,
  unidad_presion     varchar(3) not null check (unidad_presion in ('PSI', 'BAR')),
  presion_nominal    numeric(7,1) not null,        -- copia: la nominal vigente al recargar
  porcentaje_carga   numeric(5,1) not null,
  resultado          varchar(10) not null check (resultado in ('COMPLETA', 'PARCIAL')),
  compresor          text,
  observaciones      text,
  origen             varchar(12) not null default 'ESCRITORIO' check (origen in ('ESCRITORIO', 'MOVIL', 'BOT', 'SQL')),
  registrado_at      timestamptz,
  firma_metodo       varchar(20),
  firma_legajo       varchar(20),
  firma_nombre       text,
  firma_ip           text,
  firma_dispositivo  text,
  cliente_id         uuid unique,
  huella             text,
  constraint era_recarga_final_mayor check (presion_final >= presion_inicial)
);
create index era_recargas_item_idx on public.era_recargas (item_id, fecha_hora desc);
create trigger era_recargas_firma before insert on public.era_recargas
  for each row execute function public.tg_firma_registro('con_huella');
create trigger era_recargas_inmutable before update or delete on public.era_recargas
  for each row execute function public.tg_registro_inmutable();

create view public.vw_era_cilindros
with (security_invoker = true) as
select i.id as item_id, i.codigo_qr, i.nombre, i.numero_serie, i.marca_modelo, i.estado, i.activo,
       i.ubicacion, i.ubicacion_id, i.sububicacion_id, i.observaciones, i.fuera_servicio_automatico, i.motivo_estado,
       c.presion_nominal, c.unidad_presion, c.capacidad_litros, c.material, c.fecha_fabricacion,
       c.ultima_prueba_hidraulica, c.vencimiento_prueba_hidraulica, c.vida_util_hasta, c.updated_at,
       case
         when c.vencimiento_prueba_hidraulica is null then 'SIN_DATO'
         when c.vencimiento_prueba_hidraulica < public.fs_fecha_cuartel(now()) then 'VENCIDA'
         when c.vencimiento_prueba_hidraulica - public.fs_fecha_cuartel(now()) <= 60 then 'POR_VENCER'
         else 'VIGENTE' end as estado_prueba,
       (c.vida_util_hasta is not null and c.vida_util_hasta < public.fs_fecha_cuartel(now())) as vida_util_vencida,
       r.fecha_hora as ultima_recarga, r.presion_final as ultima_presion_final,
       r.porcentaje_carga as ultimo_porcentaje, r.firma_nombre as ultima_recarga_por,
       (select count(*) from public.era_recargas x where x.item_id = c.item_id)::integer as recargas
from public.era_cilindros c
join public.inventario_cuartel i on i.id = c.item_id
left join lateral (
  select fecha_hora, presion_final, porcentaje_carga, firma_nombre
    from public.era_recargas x where x.item_id = c.item_id
   order by fecha_hora desc, registrado_at desc limit 1
) r on true;

create view public.vw_era_recargas
with (security_invoker = true) as
select r.*, i.codigo_qr, i.numero_serie, i.nombre as cilindro
from public.era_recargas r
join public.inventario_cuartel i on i.id = r.item_id;

-- -----------------------------------------------------------------------------
-- Motor de estado: tareas + preventivos + vencimientos ERA
-- -----------------------------------------------------------------------------
create or replace function public.mantenimiento_motivos_item(p_item_id uuid)
returns table (tarea_id uuid, titulo text, frecuencia text, critica boolean, orden integer, estado_tarea text)
language sql
stable
security definer
set search_path = public
as $$
  select tarea_id, titulo, frecuencia::text, critica, orden, estado_tarea
    from public.vw_mantenimiento_tareas_item where item_id = p_item_id
  union all
  select preventivo_id, titulo, 'PREVENTIVO', critica, orden, estado
    from public.vw_mantenimiento_preventivos_item where item_id = p_item_id
  union all
  select null::uuid, 'Prueba hidráulica vencida (' || to_char(c.vencimiento_prueba_hidraulica, 'DD/MM/YYYY') || ')',
         'ERA', true, 0, 'VENCIDA'
    from public.era_cilindros c
   where c.item_id = p_item_id and c.vencimiento_prueba_hidraulica < public.fs_fecha_cuartel(now())
  union all
  select null::uuid, 'Vida útil vencida (' || to_char(c.vida_util_hasta, 'DD/MM/YYYY') || ')', 'ERA', true, 0, 'VENCIDA'
    from public.era_cilindros c
   where c.item_id = p_item_id and c.vida_util_hasta < public.fs_fecha_cuartel(now())
$$;

create or replace function public.mantenimiento_get_estado_general(p_item_id uuid)
returns jsonb
language sql
stable
security definer
set search_path = public
as $$
  with m as (
    select * from public.mantenimiento_motivos_item(p_item_id)
  ), t as (
    select * from public.vw_mantenimiento_tareas_item where item_id = p_item_id
  ), f as (
    select frecuencia,
           count(*)                                                    as total,
           count(*) filter (where estado_tarea in ('AL_DIA', 'POR_VENCER')) as al_dia,
           count(*) filter (where estado_tarea = 'POR_VENCER')         as por_vencer,
           count(*) filter (where estado_tarea = 'PENDIENTE')          as pendientes,
           count(*) filter (where estado_tarea = 'VENCIDA')            as vencidas,
           count(*) filter (where estado_tarea = 'FALLA')              as fallas,
           count(*) filter (where critica and estado_tarea in ('FALLA', 'VENCIDA')) as criticas_mal,
           max(ultima_fecha)                                           as ultima_revision,
           min(vence_at)                                               as proximo_vencimiento
      from t group by frecuencia
  )
  select jsonb_build_object(
    'item_id', p_item_id,
    'estado_general', case
        when exists (select 1 from m where critica and estado_tarea in ('FALLA', 'VENCIDA')) then 'FUERA_DE_SERVICIO'
        when exists (select 1 from m where estado_tarea in ('FALLA', 'VENCIDA')) then 'CON_OBSERVACIONES'
        else 'OPERATIVO' end,
    'motivos', coalesce((
        select jsonb_agg(jsonb_build_object('tarea_id', tarea_id, 'titulo', titulo, 'frecuencia', frecuencia,
                                            'estado', estado_tarea, 'critica', critica)
                         order by critica desc, frecuencia, orden)
          from m where estado_tarea in ('FALLA', 'VENCIDA')), '[]'::jsonb),
    'por_frecuencia', coalesce((
        select jsonb_object_agg(frecuencia, jsonb_build_object(
                 'total', total, 'al_dia', al_dia, 'por_vencer', por_vencer, 'pendientes', pendientes,
                 'vencidas', vencidas, 'fallas', fallas, 'criticas_mal', criticas_mal,
                 'ultima_revision', ultima_revision, 'proximo_vencimiento', proximo_vencimiento))
          from f), '{}'::jsonb),
    'evaluado_at', now()
  )
$$;

-- Ítems que el motor tiene que mirar.
create or replace function public.mantenimiento_items_evaluables()
returns setof uuid
language sql
stable
security definer
set search_path = public
as $$
  select item_id from public.vw_mantenimiento_tareas_item
  union select item_id from public.vw_mantenimiento_preventivos_item
  union select c.item_id from public.era_cilindros c join public.inventario_cuartel i on i.id = c.item_id where i.activo
$$;

create or replace function public.mantenimiento_evaluar_todo()
returns integer
language plpgsql
security definer
set search_path = public
as $$
declare
  r record;
  n integer := 0;
begin
  for r in select x as item_id from public.mantenimiento_items_evaluables() x
           union
           select id from public.inventario_cuartel where activo and fuera_servicio_automatico
  loop
    if (public.mantenimiento_aplicar_estado(r.item_id)->>'cambio')::boolean then
      n := n + 1;
    end if;
  end loop;
  return n;
end
$$;

create or replace view public.vw_mantenimiento_items
with (security_invoker = true) as
select i.id, i.codigo_qr, i.nombre, i.categoria, i.ubicacion, i.estado,
       i.fuera_servicio_automatico, i.motivo_estado,
       e.eval->>'estado_general' as estado_general,
       e.eval->'motivos'         as motivos,
       e.eval->'por_frecuencia'  as por_frecuencia
from public.inventario_cuartel i
cross join lateral (select public.mantenimiento_get_estado_general(i.id) as eval) e
where i.activo
  and i.id in (select public.mantenimiento_items_evaluables());

-- -----------------------------------------------------------------------------
-- RPC: lecturas de medidores (cualquier integrante; corrección hacia abajo: ADMIN)
-- -----------------------------------------------------------------------------
create or replace function public.rpc_mantenimiento_lectura_registrar(
  p_operador_id integer, p_item_id uuid, p_medidor text, p_valor numeric,
  p_fecha_hora timestamptz default null, p_cliente_id uuid default null, p_origen text default 'ESCRITORIO',
  p_firma jsonb default null, p_correccion boolean default false, p_motivo_correccion text default null)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_previo  record;
  v_ultima  numeric;
  v_id      uuid;
  v_huella  text;
begin
  if p_cliente_id is not null then
    select id, huella into v_previo from public.mantenimiento_lecturas where cliente_id = p_cliente_id;
    if found then
      return jsonb_build_object('ok', true, 'lectura_id', v_previo.id, 'huella', v_previo.huella, 'ya_aplicado', true);
    end if;
  end if;
  if p_operador_id is null then
    return jsonb_build_object('ok', false, 'motivo', 'SIN_OPERADOR');
  end if;
  if not exists (select 1 from public.personal_cloud where id = p_operador_id and activo) then
    return jsonb_build_object('ok', false, 'motivo', 'OPERADOR_DESCONOCIDO');
  end if;
  if coalesce(p_medidor, '') not in ('ODOMETRO_KM', 'HORAS_BOMBA', 'HORAS_MOTOR') then
    return jsonb_build_object('ok', false, 'motivo', 'MEDIDOR_INVALIDO');
  end if;
  if p_valor is null or p_valor < 0 or p_valor > 9999999 then
    return jsonb_build_object('ok', false, 'motivo', 'VALOR_INVALIDO');
  end if;
  if coalesce(p_origen, '') not in ('ESCRITORIO', 'MOVIL', 'BOT', 'SQL') then
    return jsonb_build_object('ok', false, 'motivo', 'ORIGEN_INVALIDO');
  end if;
  if not public.fecha_cliente_valida(p_fecha_hora) then
    return jsonb_build_object('ok', false, 'motivo', 'FECHA_FUERA_DE_RANGO');
  end if;
  if not exists (select 1 from public.inventario_cuartel where id = p_item_id and activo) then
    return jsonb_build_object('ok', false, 'motivo', 'ITEM_INEXISTENTE_O_DADO_DE_BAJA');
  end if;
  select valor into v_ultima from public.vw_mantenimiento_lecturas_actuales
   where item_id = p_item_id and medidor = p_medidor;
  if v_ultima is not null and p_valor < v_ultima then
    if not coalesce(p_correccion, false) then
      return jsonb_build_object('ok', false, 'motivo', 'LECTURA_MENOR_A_LA_ANTERIOR', 'ultima', v_ultima);
    end if;
    if public.inventario_operador_motivo(p_operador_id) is not null then
      return jsonb_build_object('ok', false, 'motivo', 'CORRECCION_SOLO_ADMIN');
    end if;
    if length(trim(coalesce(p_motivo_correccion, ''))) = 0 then
      return jsonb_build_object('ok', false, 'motivo', 'FALTA_MOTIVO_CORRECCION');
    end if;
  end if;

  insert into public.mantenimiento_lecturas
    (item_id, medidor, valor, fecha_hora, responsable_id, origen, es_correccion, motivo_correccion,
     firma_metodo, firma_ip, firma_dispositivo, cliente_id)
  values (p_item_id, p_medidor, p_valor, least(coalesce(p_fecha_hora, clock_timestamp()), clock_timestamp()),
          p_operador_id, p_origen, coalesce(p_correccion, false) and v_ultima is not null and p_valor < v_ultima,
          case when coalesce(p_correccion, false) and v_ultima is not null and p_valor < v_ultima
               then trim(p_motivo_correccion) end,
          coalesce(public.fs_firma_texto(p_firma, 'metodo'), 'OPERADOR_ESCRITORIO'),
          public.fs_firma_texto(p_firma, 'ip'), public.fs_firma_texto(p_firma, 'dispositivo'), p_cliente_id)
  returning id, huella into v_id, v_huella;

  perform public.mantenimiento_aplicar_estado(p_item_id);
  return jsonb_build_object('ok', true, 'lectura_id', v_id, 'huella', v_huella, 'anterior', v_ultima);
end
$$;

-- -----------------------------------------------------------------------------
-- RPC: plantillas de preventivos (solo ADMIN)
-- p_datos: {titulo, descripcion, categoria | item_id, medidor, intervalo, aviso_antes,
--           intervalo_dias, aviso_dias, critica, orden}
-- -----------------------------------------------------------------------------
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
  v_fila   public.mantenimiento_preventivos;
begin
  if v_motivo is not null then
    return jsonb_build_object('ok', false, 'motivo', v_motivo);
  end if;
  if length(trim(coalesce(p_datos->>'titulo', ''))) = 0 then
    return jsonb_build_object('ok', false, 'motivo', 'DATOS_INCOMPLETOS');
  end if;
  if (v_item is null) = (v_cat is null) then
    return jsonb_build_object('ok', false, 'motivo', 'ALCANCE_INVALIDO');
  end if;
  if v_item is not null and not exists (select 1 from public.inventario_cuartel where id = v_item and activo) then
    return jsonb_build_object('ok', false, 'motivo', 'ITEM_INEXISTENTE_O_DADO_DE_BAJA');
  end if;
  if p_id is null then
    insert into public.mantenimiento_preventivos
      (titulo, descripcion, categoria, item_id, medidor, intervalo, aviso_antes, intervalo_dias, aviso_dias,
       critica, orden, creado_por_id, modificado_por_id)
    values
      (trim(p_datos->>'titulo'), nullif(trim(coalesce(p_datos->>'descripcion', '')), ''), v_cat, v_item,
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
      categoria = v_cat, item_id = v_item,
      medidor = nullif(p_datos->>'medidor', ''),
      intervalo = nullif(p_datos->>'intervalo', '')::numeric,
      aviso_antes = coalesce(nullif(p_datos->>'aviso_antes', '')::numeric, 0),
      intervalo_dias = nullif(p_datos->>'intervalo_dias', '')::integer,
      aviso_dias = coalesce(nullif(p_datos->>'aviso_dias', '')::integer, 0),
      critica = coalesce((p_datos->>'critica')::boolean, critica),
      orden = coalesce(nullif(p_datos->>'orden', '')::integer, orden),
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

create or replace function public.rpc_mantenimiento_preventivo_desactivar(p_operador_id integer, p_id uuid)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_motivo text := public.inventario_operador_motivo(p_operador_id);
begin
  if v_motivo is not null then
    return jsonb_build_object('ok', false, 'motivo', v_motivo);
  end if;
  update public.mantenimiento_preventivos set activo = false, modificado_por_id = p_operador_id
   where id = p_id and activo;
  if not found then
    return jsonb_build_object('ok', false, 'motivo', 'PREVENTIVO_INEXISTENTE');
  end if;
  perform public.mantenimiento_evaluar_todo();
  return jsonb_build_object('ok', true, 'id', p_id);
end
$$;

-- -----------------------------------------------------------------------------
-- RPC: registrar un preventivo realizado (cualquier integrante; queda firmado)
-- -----------------------------------------------------------------------------
create or replace function public.rpc_mantenimiento_preventivo_ejecutar(
  p_operador_id integer, p_preventivo_id uuid, p_item_id uuid, p_valor_medidor numeric,
  p_taller text default null, p_observaciones text default null, p_fecha_hora timestamptz default null,
  p_cliente_id uuid default null, p_origen text default 'ESCRITORIO', p_firma jsonb default null)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_previo record;
  v_prev   record;
  v_ultima numeric;
  v_id     uuid;
  v_huella text;
  v_fecha  timestamptz := least(coalesce(p_fecha_hora, clock_timestamp()), clock_timestamp());
begin
  if p_cliente_id is not null then
    select id, huella into v_previo from public.mantenimiento_preventivo_ejecuciones where cliente_id = p_cliente_id;
    if found then
      return jsonb_build_object('ok', true, 'ejecucion_id', v_previo.id, 'huella', v_previo.huella, 'ya_aplicado', true);
    end if;
  end if;
  if p_operador_id is null then
    return jsonb_build_object('ok', false, 'motivo', 'SIN_OPERADOR');
  end if;
  if not exists (select 1 from public.personal_cloud where id = p_operador_id and activo) then
    return jsonb_build_object('ok', false, 'motivo', 'OPERADOR_DESCONOCIDO');
  end if;
  if coalesce(p_origen, '') not in ('ESCRITORIO', 'MOVIL', 'BOT', 'SQL') then
    return jsonb_build_object('ok', false, 'motivo', 'ORIGEN_INVALIDO');
  end if;
  if not public.fecha_cliente_valida(p_fecha_hora) then
    return jsonb_build_object('ok', false, 'motivo', 'FECHA_FUERA_DE_RANGO');
  end if;
  select preventivo_id, titulo, medidor into v_prev
    from public.vw_mantenimiento_preventivos_item where preventivo_id = p_preventivo_id and item_id = p_item_id;
  if not found then
    return jsonb_build_object('ok', false, 'motivo', 'PREVENTIVO_NO_APLICA');
  end if;
  if v_prev.medidor is not null then
    if p_valor_medidor is null or p_valor_medidor < 0 then
      return jsonb_build_object('ok', false, 'motivo', 'FALTA_VALOR_MEDIDOR');
    end if;
    select valor into v_ultima from public.vw_mantenimiento_lecturas_actuales
     where item_id = p_item_id and medidor = v_prev.medidor;
  end if;

  insert into public.mantenimiento_preventivo_ejecuciones
    (preventivo_id, item_id, titulo, valor_medidor, fecha_hora, responsable_id, taller, observaciones, origen,
     firma_metodo, firma_ip, firma_dispositivo, cliente_id)
  values (p_preventivo_id, p_item_id, v_prev.titulo, case when v_prev.medidor is not null then p_valor_medidor end,
          v_fecha, p_operador_id, nullif(trim(coalesce(p_taller, '')), ''),
          nullif(trim(coalesce(p_observaciones, '')), ''), p_origen,
          coalesce(public.fs_firma_texto(p_firma, 'metodo'), 'OPERADOR_ESCRITORIO'),
          public.fs_firma_texto(p_firma, 'ip'), public.fs_firma_texto(p_firma, 'dispositivo'), p_cliente_id)
  returning id, huella into v_id, v_huella;

  -- El valor del service es también una lectura del medidor (si avanza).
  if v_prev.medidor is not null and (v_ultima is null or p_valor_medidor > v_ultima) then
    insert into public.mantenimiento_lecturas
      (item_id, medidor, valor, fecha_hora, responsable_id, origen, firma_metodo, firma_ip, firma_dispositivo)
    values (p_item_id, v_prev.medidor, p_valor_medidor, v_fecha, p_operador_id, p_origen,
            coalesce(public.fs_firma_texto(p_firma, 'metodo'), 'OPERADOR_ESCRITORIO'),
            public.fs_firma_texto(p_firma, 'ip'), public.fs_firma_texto(p_firma, 'dispositivo'));
  end if;

  perform public.mantenimiento_aplicar_estado(p_item_id);
  return jsonb_build_object('ok', true, 'ejecucion_id', v_id, 'huella', v_huella);
end
$$;

-- -----------------------------------------------------------------------------
-- Control de inventario por ubicación (no altera el inventario)
-- -----------------------------------------------------------------------------
create table public.inventario_controles (
  id                 uuid primary key default gen_random_uuid(),
  ubicacion_id       uuid not null references public.inventario_ubicaciones(id),
  responsable_id     integer not null references public.personal_cloud(id),
  fecha_hora         timestamptz not null,
  resultado          varchar(14) not null check (resultado in ('COMPLETO', 'CON_NOVEDADES')),
  total_items        integer not null,
  presentes          integer not null,
  faltantes          integer not null,
  danados            integer not null,
  observaciones      text,
  origen             varchar(12) not null default 'ESCRITORIO' check (origen in ('ESCRITORIO', 'MOVIL', 'BOT', 'SQL')),
  registrado_at      timestamptz,
  firma_metodo       varchar(20),
  firma_legajo       varchar(20),
  firma_nombre       text,
  firma_ip           text,
  firma_dispositivo  text,
  cliente_id         uuid unique,
  huella             text
);
create index inventario_controles_ubicacion_idx on public.inventario_controles (ubicacion_id, fecha_hora desc);
create trigger inventario_controles_firma before insert on public.inventario_controles
  for each row execute function public.tg_firma_registro();
create trigger inventario_controles_inmutable before update or delete on public.inventario_controles
  for each row execute function public.tg_registro_inmutable();

create table public.inventario_control_items (
  control_id         uuid not null references public.inventario_controles(id),
  item_id            uuid not null references public.inventario_cuartel(id),
  codigo_qr          text not null,     -- copias al momento del control
  nombre             text not null,
  sububicacion       text,
  cantidad_esperada  integer not null,
  estado             varchar(10) not null check (estado in ('PRESENTE', 'FALTANTE', 'DANADO')),
  observacion        text,
  primary key (control_id, item_id),
  constraint control_novedad_con_observacion check (estado = 'PRESENTE' or length(trim(coalesce(observacion, ''))) > 0)
);
create index inventario_control_items_item_idx on public.inventario_control_items (item_id);
create trigger inventario_control_items_inmutable before update or delete on public.inventario_control_items
  for each row execute function public.tg_registro_inmutable();

create or replace function public.huella_inventario_control(p_id uuid)
returns text
language sql
stable
security definer
set search_path = public
set timezone = 'UTC'
as $$
  select public.fs_huella(jsonb_build_object(
           'control', to_jsonb(c) - 'huella',
           'items', coalesce((select jsonb_agg(to_jsonb(x) order by x.item_id)
                                from public.inventario_control_items x where x.control_id = c.id), '[]'::jsonb)))
    from public.inventario_controles c where c.id = p_id
$$;

-- Ítems a controlar en una ubicación (todos los activos menos el propio vehículo).
create or replace view public.vw_inventario_control_items_esperados
with (security_invoker = true) as
select i.ubicacion_id, i.id as item_id, i.codigo_qr, i.nombre, i.cantidad, i.numero_correlativo, i.estado,
       i.sububicacion_id, s.nombre as sububicacion, coalesce(s.orden, 0) as sububicacion_orden
from public.inventario_cuartel i
left join public.inventario_sububicaciones s on s.id = i.sububicacion_id
where i.activo and i.numero_correlativo is distinct from 0;

-- p_items: [{"item_id": "...", "estado": "PRESENTE|FALTANTE|DANADO", "observacion": "..."}]
create or replace function public.rpc_inventario_control_registrar(
  p_operador_id integer, p_ubicacion_id uuid, p_items jsonb, p_observaciones text default null,
  p_fecha_hora timestamptz default null, p_cliente_id uuid default null, p_origen text default 'ESCRITORIO',
  p_firma jsonb default null)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_previo     record;
  v_esperados  uuid[];
  v_recibidos  uuid[];
  v_faltan     integer;
  v_sin_obs    text;
  v_id         uuid;
  v_huella     text;
  v_presentes  integer;
  v_faltantes  integer;
  v_danados    integer;
begin
  if p_cliente_id is not null then
    select id, resultado, presentes, faltantes, danados, huella into v_previo
      from public.inventario_controles where cliente_id = p_cliente_id;
    if found then
      return jsonb_build_object('ok', true, 'control_id', v_previo.id, 'resultado', v_previo.resultado,
                                'presentes', v_previo.presentes, 'faltantes', v_previo.faltantes,
                                'danados', v_previo.danados, 'huella', v_previo.huella, 'ya_aplicado', true);
    end if;
  end if;
  if p_operador_id is null then
    return jsonb_build_object('ok', false, 'motivo', 'SIN_OPERADOR');
  end if;
  if not exists (select 1 from public.personal_cloud where id = p_operador_id and activo) then
    return jsonb_build_object('ok', false, 'motivo', 'OPERADOR_DESCONOCIDO');
  end if;
  if coalesce(p_origen, '') not in ('ESCRITORIO', 'MOVIL', 'BOT', 'SQL') then
    return jsonb_build_object('ok', false, 'motivo', 'ORIGEN_INVALIDO');
  end if;
  if not public.fecha_cliente_valida(p_fecha_hora) then
    return jsonb_build_object('ok', false, 'motivo', 'FECHA_FUERA_DE_RANGO');
  end if;
  if not exists (select 1 from public.inventario_ubicaciones where id = p_ubicacion_id and activo) then
    return jsonb_build_object('ok', false, 'motivo', 'UBICACION_INEXISTENTE');
  end if;
  if jsonb_typeof(p_items) is distinct from 'array' then
    return jsonb_build_object('ok', false, 'motivo', 'ITEMS_INVALIDOS');
  end if;
  select array_agg(item_id) into v_esperados
    from public.vw_inventario_control_items_esperados where ubicacion_id = p_ubicacion_id;
  if v_esperados is null then
    return jsonb_build_object('ok', false, 'motivo', 'UBICACION_SIN_ITEMS');
  end if;
  if exists (select 1 from jsonb_array_elements(p_items) x
              where coalesce(x->>'estado', '') not in ('PRESENTE', 'FALTANTE', 'DANADO')
                 or coalesce(x->>'item_id', '') !~ '^[0-9a-f-]{36}$') then
    return jsonb_build_object('ok', false, 'motivo', 'ITEMS_INVALIDOS');
  end if;
  select coalesce(array_agg((x->>'item_id')::uuid), '{}'::uuid[]) into v_recibidos from jsonb_array_elements(p_items) x;
  if (select count(*) from unnest(v_recibidos)) <> (select count(distinct u) from unnest(v_recibidos) u)
     or exists (select 1 from unnest(v_recibidos) u where u <> all (v_esperados)) then
    return jsonb_build_object('ok', false, 'motivo', 'ITEM_AJENO');
  end if;
  select count(*) into v_faltan from unnest(v_esperados) e where e <> all (v_recibidos);
  if v_faltan > 0 then
    return jsonb_build_object('ok', false, 'motivo', 'ITEMS_INCOMPLETOS', 'faltantes', v_faltan);
  end if;
  select e.codigo_qr || ' ' || e.nombre into v_sin_obs
    from jsonb_array_elements(p_items) x
    join public.vw_inventario_control_items_esperados e on e.item_id = (x->>'item_id')::uuid
   where x->>'estado' <> 'PRESENTE' and length(trim(coalesce(x->>'observacion', ''))) = 0
   limit 1;
  if v_sin_obs is not null then
    return jsonb_build_object('ok', false, 'motivo', 'FALTA_OBSERVACION', 'item', v_sin_obs);
  end if;

  select count(*) filter (where x->>'estado' = 'PRESENTE'), count(*) filter (where x->>'estado' = 'FALTANTE'),
         count(*) filter (where x->>'estado' = 'DANADO')
    into v_presentes, v_faltantes, v_danados
    from jsonb_array_elements(p_items) x;

  insert into public.inventario_controles
    (ubicacion_id, responsable_id, fecha_hora, resultado, total_items, presentes, faltantes, danados,
     observaciones, origen, firma_metodo, firma_ip, firma_dispositivo, cliente_id)
  values (p_ubicacion_id, p_operador_id, least(coalesce(p_fecha_hora, clock_timestamp()), clock_timestamp()),
          case when v_faltantes + v_danados = 0 then 'COMPLETO' else 'CON_NOVEDADES' end,
          cardinality(v_esperados), v_presentes, v_faltantes, v_danados,
          nullif(trim(coalesce(p_observaciones, '')), ''), p_origen,
          coalesce(public.fs_firma_texto(p_firma, 'metodo'), 'OPERADOR_ESCRITORIO'),
          public.fs_firma_texto(p_firma, 'ip'), public.fs_firma_texto(p_firma, 'dispositivo'), p_cliente_id)
  returning id into v_id;

  insert into public.inventario_control_items
    (control_id, item_id, codigo_qr, nombre, sububicacion, cantidad_esperada, estado, observacion)
  select v_id, e.item_id, e.codigo_qr, e.nombre, e.sububicacion, e.cantidad, x->>'estado',
         nullif(trim(coalesce(x->>'observacion', '')), '')
    from jsonb_array_elements(p_items) x
    join public.vw_inventario_control_items_esperados e on e.item_id = (x->>'item_id')::uuid;

  v_huella := public.huella_inventario_control(v_id);
  update public.inventario_controles set huella = v_huella where id = v_id;

  return jsonb_build_object('ok', true, 'control_id', v_id,
                            'resultado', case when v_faltantes + v_danados = 0 then 'COMPLETO' else 'CON_NOVEDADES' end,
                            'presentes', v_presentes, 'faltantes', v_faltantes, 'danados', v_danados,
                            'huella', v_huella);
end
$$;

create view public.vw_inventario_controles
with (security_invoker = true) as
select c.*, u.codigo as ubicacion_codigo, u.nombre as ubicacion_nombre
from public.inventario_controles c
join public.inventario_ubicaciones u on u.id = c.ubicacion_id;

-- Semáforo del control de inventario por ubicación.
create view public.vw_inventario_control_estado
with (security_invoker = true) as
select u.id as ubicacion_id, u.codigo, u.nombre, u.tipo, u.frecuencia_control, u.orden,
       c.id as ultimo_control_id, c.fecha_hora as ultimo_control, c.resultado as ultimo_resultado,
       c.firma_nombre as ultimo_responsable, c.faltantes as ultimos_faltantes, c.danados as ultimos_danados,
       public.fs_dias_desde(coalesce(c.fecha_hora, u.created_at)) as dias_transcurridos,
       public.fs_estado_por_dias(u.frecuencia_control, public.fs_dias_desde(coalesce(c.fecha_hora, u.created_at)),
                                 c.id is null) as estado,
       public.fs_semaforo(public.fs_estado_por_dias(u.frecuencia_control,
                                 public.fs_dias_desde(coalesce(c.fecha_hora, u.created_at)), c.id is null)) as semaforo,
       (select count(*) from public.vw_inventario_control_items_esperados e where e.ubicacion_id = u.id)::integer
                                         as items_a_controlar
from public.inventario_ubicaciones u
left join lateral (
  select * from public.inventario_controles x where x.ubicacion_id = u.id
   order by x.fecha_hora desc, x.registrado_at desc limit 1
) c on true
where u.activo;

-- Novedades vigentes: ítems activos cuyo ÚLTIMO control no fue PRESENTE.
create view public.vw_inventario_novedades
with (security_invoker = true) as
select i.id as item_id, i.codigo_qr, i.nombre, i.ubicacion, i.ubicacion_id,
       ci.estado, ci.observacion, c.fecha_hora, c.firma_nombre as reportado_por, c.id as control_id
from public.inventario_cuartel i
join lateral (
  select x.control_id, x.estado, x.observacion
    from public.inventario_control_items x
    join public.inventario_controles cc on cc.id = x.control_id
   where x.item_id = i.id
   order by cc.fecha_hora desc, cc.registrado_at desc limit 1
) ci on true
join public.inventario_controles c on c.id = ci.control_id
where i.activo and ci.estado <> 'PRESENTE';

-- -----------------------------------------------------------------------------
-- RPC: cilindros ERA (ABM: solo ADMIN; crea / edita el ítem del inventario)
-- p_datos: campos del ítem (nombre, ubicacion_id, sububicacion_id, numero_serie,
--          marca_modelo, codigo_qr, estado, observaciones) + presion_nominal,
--          unidad_presion, capacidad_litros, material, fecha_fabricacion,
--          ultima_prueba_hidraulica, vencimiento_prueba_hidraulica, vida_util_hasta
-- -----------------------------------------------------------------------------
create or replace function public.rpc_era_cilindro_guardar(p_operador_id integer, p_item_id uuid, p_datos jsonb)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_motivo text := public.inventario_operador_motivo(p_operador_id);
  v_serie  text := nullif(upper(trim(coalesce(p_datos->>'numero_serie', ''))), '');
  v_item   jsonb;
  v_r      jsonb;
  v_id     uuid;
  v_era    public.era_cilindros;
begin
  if v_motivo is not null then
    return jsonb_build_object('ok', false, 'motivo', v_motivo);
  end if;
  if v_serie is null then
    return jsonb_build_object('ok', false, 'motivo', 'FALTA_NUMERO_SERIE');
  end if;
  if p_item_id is not null and not exists (select 1 from public.era_cilindros where item_id = p_item_id) then
    return jsonb_build_object('ok', false, 'motivo', 'NO_ES_CILINDRO_ERA');
  end if;
  if exists (select 1 from public.era_cilindros c join public.inventario_cuartel i on i.id = c.item_id
              where i.activo and upper(i.numero_serie) = v_serie and c.item_id is distinct from p_item_id) then
    return jsonb_build_object('ok', false, 'motivo', 'SERIE_DUPLICADA');
  end if;

  v_item := p_datos || jsonb_build_object('categoria', 'PROTECCION_RESPIRATORIA', 'numero_serie', v_serie,
                                          'nombre', coalesce(nullif(trim(coalesce(p_datos->>'nombre', '')), ''),
                                                             'Cilindro ERA ' || v_serie));
  v_r := public.rpc_inventario_guardar(p_operador_id, p_item_id, v_item);
  if not (v_r->>'ok')::boolean then
    return v_r;
  end if;
  v_id := (v_r->'item'->>'id')::uuid;
  perform public.fs_set_operador(p_operador_id);

  insert into public.era_cilindros
    (item_id, presion_nominal, unidad_presion, capacidad_litros, material, fecha_fabricacion,
     ultima_prueba_hidraulica, vencimiento_prueba_hidraulica, vida_util_hasta, creado_por_id, modificado_por_id)
  values
    (v_id, coalesce(nullif(p_datos->>'presion_nominal', '')::numeric,
                    case when p_datos->>'unidad_presion' = 'BAR' then 300 else 2216 end),
     coalesce(nullif(p_datos->>'unidad_presion', ''), 'PSI'),
     nullif(p_datos->>'capacidad_litros', '')::numeric, nullif(p_datos->>'material', ''),
     nullif(p_datos->>'fecha_fabricacion', '')::date, nullif(p_datos->>'ultima_prueba_hidraulica', '')::date,
     nullif(p_datos->>'vencimiento_prueba_hidraulica', '')::date, nullif(p_datos->>'vida_util_hasta', '')::date,
     p_operador_id, p_operador_id)
  on conflict (item_id) do update set
    presion_nominal = excluded.presion_nominal, unidad_presion = excluded.unidad_presion,
    capacidad_litros = excluded.capacidad_litros, material = excluded.material,
    fecha_fabricacion = excluded.fecha_fabricacion, ultima_prueba_hidraulica = excluded.ultima_prueba_hidraulica,
    vencimiento_prueba_hidraulica = excluded.vencimiento_prueba_hidraulica,
    vida_util_hasta = excluded.vida_util_hasta, modificado_por_id = p_operador_id
  returning * into v_era;

  perform public.mantenimiento_aplicar_estado(v_id);
  return jsonb_build_object('ok', true, 'item', v_r->'item', 'cilindro', to_jsonb(v_era));
exception
  when check_violation or invalid_text_representation or invalid_datetime_format or datetime_field_overflow then
    return jsonb_build_object('ok', false, 'motivo', 'DATOS_INVALIDOS', 'detalle', sqlerrm);
end
$$;

-- -----------------------------------------------------------------------------
-- RPC: recarga de un cilindro ERA (cualquier integrante; queda firmada)
-- -----------------------------------------------------------------------------
create or replace function public.rpc_era_recarga_registrar(
  p_operador_id integer, p_item_id uuid, p_presion_inicial numeric, p_presion_final numeric,
  p_compresor text default null, p_observaciones text default null, p_fecha_hora timestamptz default null,
  p_cliente_id uuid default null, p_origen text default 'ESCRITORIO', p_firma jsonb default null)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_previo  record;
  v_cil     record;
  v_hoy     date := public.fs_fecha_cuartel(now());
  v_pct     numeric;
  v_res     text;
  v_id      uuid;
  v_huella  text;
  v_avisos  jsonb := '[]'::jsonb;
begin
  if p_cliente_id is not null then
    select id, resultado, porcentaje_carga, huella into v_previo from public.era_recargas where cliente_id = p_cliente_id;
    if found then
      return jsonb_build_object('ok', true, 'recarga_id', v_previo.id, 'resultado', v_previo.resultado,
                                'porcentaje_carga', v_previo.porcentaje_carga, 'huella', v_previo.huella,
                                'ya_aplicado', true);
    end if;
  end if;
  if p_operador_id is null then
    return jsonb_build_object('ok', false, 'motivo', 'SIN_OPERADOR');
  end if;
  if not exists (select 1 from public.personal_cloud where id = p_operador_id and activo) then
    return jsonb_build_object('ok', false, 'motivo', 'OPERADOR_DESCONOCIDO');
  end if;
  if coalesce(p_origen, '') not in ('ESCRITORIO', 'MOVIL', 'BOT', 'SQL') then
    return jsonb_build_object('ok', false, 'motivo', 'ORIGEN_INVALIDO');
  end if;
  if not public.fecha_cliente_valida(p_fecha_hora) then
    return jsonb_build_object('ok', false, 'motivo', 'FECHA_FUERA_DE_RANGO');
  end if;
  select c.*, i.estado, i.activo, i.motivo_estado into v_cil
    from public.era_cilindros c join public.inventario_cuartel i on i.id = c.item_id
   where c.item_id = p_item_id;
  if not found or not v_cil.activo then
    return jsonb_build_object('ok', false, 'motivo', 'CILINDRO_INEXISTENTE');
  end if;
  if v_cil.vencimiento_prueba_hidraulica < v_hoy then
    return jsonb_build_object('ok', false, 'motivo', 'PRUEBA_HIDRAULICA_VENCIDA',
                              'vencimiento', v_cil.vencimiento_prueba_hidraulica);
  end if;
  if v_cil.vida_util_hasta < v_hoy then
    return jsonb_build_object('ok', false, 'motivo', 'VIDA_UTIL_VENCIDA', 'vida_util_hasta', v_cil.vida_util_hasta);
  end if;
  if v_cil.estado <> 'OPERATIVO' then
    return jsonb_build_object('ok', false, 'motivo', 'CILINDRO_FUERA_DE_SERVICIO', 'detalle', v_cil.motivo_estado);
  end if;
  if p_presion_inicial is null or p_presion_final is null or p_presion_inicial < 0 then
    return jsonb_build_object('ok', false, 'motivo', 'PRESIONES_INVALIDAS');
  end if;
  if p_presion_final < p_presion_inicial then
    return jsonb_build_object('ok', false, 'motivo', 'PRESION_FINAL_MENOR');
  end if;
  if p_presion_final > v_cil.presion_nominal * 1.10 then
    return jsonb_build_object('ok', false, 'motivo', 'SOBREPRESION',
                              'maximo', round(v_cil.presion_nominal * 1.10, 1), 'unidad', v_cil.unidad_presion);
  end if;
  if v_cil.vencimiento_prueba_hidraulica is null then
    v_avisos := v_avisos || jsonb_build_array('SIN_DATO_PRUEBA_HIDRAULICA');
  elsif v_cil.vencimiento_prueba_hidraulica - v_hoy <= 60 then
    v_avisos := v_avisos || jsonb_build_array('PRUEBA_HIDRAULICA_POR_VENCER');
  end if;

  v_pct := round(p_presion_final * 100 / v_cil.presion_nominal, 1);
  v_res := case when p_presion_final >= v_cil.presion_nominal * 0.90 then 'COMPLETA' else 'PARCIAL' end;

  insert into public.era_recargas
    (item_id, responsable_id, fecha_hora, presion_inicial, presion_final, unidad_presion, presion_nominal,
     porcentaje_carga, resultado, compresor, observaciones, origen, firma_metodo, firma_ip, firma_dispositivo,
     cliente_id)
  values (p_item_id, p_operador_id, least(coalesce(p_fecha_hora, clock_timestamp()), clock_timestamp()),
          p_presion_inicial, p_presion_final, v_cil.unidad_presion, v_cil.presion_nominal, v_pct, v_res,
          nullif(trim(coalesce(p_compresor, '')), ''), nullif(trim(coalesce(p_observaciones, '')), ''), p_origen,
          coalesce(public.fs_firma_texto(p_firma, 'metodo'), 'OPERADOR_ESCRITORIO'),
          public.fs_firma_texto(p_firma, 'ip'), public.fs_firma_texto(p_firma, 'dispositivo'), p_cliente_id)
  returning id, huella into v_id, v_huella;

  return jsonb_build_object('ok', true, 'recarga_id', v_id, 'resultado', v_res, 'porcentaje_carga', v_pct,
                            'unidad', v_cil.unidad_presion, 'avisos', v_avisos, 'huella', v_huella);
exception
  when check_violation then
    return jsonb_build_object('ok', false, 'motivo', 'PRESIONES_INVALIDAS', 'detalle', sqlerrm);
end
$$;

-- -----------------------------------------------------------------------------
-- Verificación de huellas (peritaje: ¿el registro sigue íntegro?)
-- p_tipo: CHECKLIST | CONTROL | LECTURA | PREVENTIVO | RECARGA | AUDITORIA
-- -----------------------------------------------------------------------------
create or replace function public.fs_verificar_huella(p_tipo text, p_id text)
returns jsonb
language plpgsql
stable
security definer
set search_path = public
set timezone = 'UTC'
as $$
declare
  v_guardada  text;
  v_calculada text;
begin
  case upper(p_tipo)
    when 'CHECKLIST' then
      select huella, public.huella_mantenimiento_registro(id) into v_guardada, v_calculada
        from public.mantenimiento_registros where id = p_id::uuid;
    when 'CONTROL' then
      select huella, public.huella_inventario_control(id) into v_guardada, v_calculada
        from public.inventario_controles where id = p_id::uuid;
    when 'LECTURA' then
      select huella, public.fs_huella(to_jsonb(x) - 'huella') into v_guardada, v_calculada
        from public.mantenimiento_lecturas x where id = p_id::uuid;
    when 'PREVENTIVO' then
      select huella, public.fs_huella(to_jsonb(x) - 'huella') into v_guardada, v_calculada
        from public.mantenimiento_preventivo_ejecuciones x where id = p_id::uuid;
    when 'RECARGA' then
      select huella, public.fs_huella(to_jsonb(x) - 'huella') into v_guardada, v_calculada
        from public.era_recargas x where id = p_id::uuid;
    when 'AUDITORIA' then
      select huella, public.fs_huella(jsonb_build_object('tabla', tabla, 'operacion', operacion,
                                                         'operador', operador_id, 'cambios', cambios,
                                                         'despues', despues))
        into v_guardada, v_calculada
        from public.inventario_auditoria where id = p_id::bigint;
    else
      return jsonb_build_object('ok', false, 'motivo', 'TIPO_INVALIDO');
  end case;
  if v_guardada is null and v_calculada is null then
    return jsonb_build_object('ok', false, 'motivo', 'REGISTRO_INEXISTENTE');
  end if;
  return jsonb_build_object('ok', true, 'integro', v_guardada is not null and v_guardada = v_calculada,
                            'huella_guardada', v_guardada, 'huella_calculada', v_calculada);
end
$$;

-- -----------------------------------------------------------------------------
-- Preventivos de ejemplo (editables / desactivables por un ADMIN)
-- -----------------------------------------------------------------------------
insert into public.mantenimiento_preventivos
  (titulo, descripcion, categoria, medidor, intervalo, aviso_antes, intervalo_dias, aviso_dias, critica, orden) values
  ('Service de motor (aceite y filtros)', 'Cambio de aceite, filtro de aceite, aire y combustible.',
   'VEHICULO', 'ODOMETRO_KM', 10000, 1000, 365, 30, false, 10),
  ('Service de bomba', 'Lubricación, sellos y prueba de caudal / presión de la bomba.',
   'VEHICULO', 'HORAS_BOMBA', 100, 10, 365, 30, false, 20);

-- -----------------------------------------------------------------------------
-- Permisos
-- -----------------------------------------------------------------------------
alter table public.mantenimiento_frecuencias enable row level security;
alter table public.mantenimiento_lecturas enable row level security;
alter table public.mantenimiento_preventivos enable row level security;
alter table public.mantenimiento_preventivo_ejecuciones enable row level security;
alter table public.inventario_controles enable row level security;
alter table public.inventario_control_items enable row level security;
alter table public.era_cilindros enable row level security;
alter table public.era_recargas enable row level security;
revoke all on public.mantenimiento_frecuencias, public.mantenimiento_lecturas, public.mantenimiento_preventivos,
              public.mantenimiento_preventivo_ejecuciones, public.inventario_controles,
              public.inventario_control_items, public.era_cilindros, public.era_recargas
  from anon, authenticated, service_role;
grant select on public.mantenimiento_frecuencias, public.mantenimiento_lecturas, public.mantenimiento_preventivos,
                public.mantenimiento_preventivo_ejecuciones, public.inventario_controles,
                public.inventario_control_items, public.era_cilindros, public.era_recargas
  to service_role;
grant select on public.vw_mantenimiento_lecturas_actuales, public.vw_mantenimiento_preventivos_item,
                public.vw_era_cilindros, public.vw_era_recargas, public.vw_inventario_control_items_esperados,
                public.vw_inventario_controles, public.vw_inventario_control_estado, public.vw_inventario_novedades
  to service_role;
revoke all on public.vw_mantenimiento_lecturas_actuales, public.vw_mantenimiento_preventivos_item,
              public.vw_era_cilindros, public.vw_era_recargas, public.vw_inventario_control_items_esperados,
              public.vw_inventario_controles, public.vw_inventario_control_estado, public.vw_inventario_novedades
  from anon, authenticated;

revoke all on function public.rpc_mantenimiento_registrar(integer, uuid, text, jsonb, text, timestamptz, uuid, text, jsonb)
  from public, anon, authenticated;
revoke all on function public.rpc_mantenimiento_frecuencia_guardar(integer, text, jsonb) from public, anon, authenticated;
revoke all on function public.rpc_mantenimiento_lectura_registrar(integer, uuid, text, numeric, timestamptz, uuid, text, jsonb, boolean, text)
  from public, anon, authenticated;
revoke all on function public.rpc_mantenimiento_preventivo_guardar(integer, uuid, jsonb) from public, anon, authenticated;
revoke all on function public.rpc_mantenimiento_preventivo_desactivar(integer, uuid) from public, anon, authenticated;
revoke all on function public.rpc_mantenimiento_preventivo_ejecutar(integer, uuid, uuid, numeric, text, text, timestamptz, uuid, text, jsonb)
  from public, anon, authenticated;
revoke all on function public.rpc_inventario_control_registrar(integer, uuid, jsonb, text, timestamptz, uuid, text, jsonb)
  from public, anon, authenticated;
revoke all on function public.rpc_era_cilindro_guardar(integer, uuid, jsonb) from public, anon, authenticated;
revoke all on function public.rpc_era_recarga_registrar(integer, uuid, numeric, numeric, text, text, timestamptz, uuid, text, jsonb)
  from public, anon, authenticated;
revoke all on function public.fs_verificar_huella(text, text) from public, anon, authenticated;
revoke all on function public.mantenimiento_motivos_item(uuid) from public, anon, authenticated;
revoke all on function public.mantenimiento_items_evaluables() from public, anon, authenticated;

grant execute on function public.rpc_mantenimiento_registrar(integer, uuid, text, jsonb, text, timestamptz, uuid, text, jsonb)
  to service_role;
grant execute on function public.rpc_mantenimiento_frecuencia_guardar(integer, text, jsonb) to service_role;
grant execute on function public.rpc_mantenimiento_lectura_registrar(integer, uuid, text, numeric, timestamptz, uuid, text, jsonb, boolean, text)
  to service_role;
grant execute on function public.rpc_mantenimiento_preventivo_guardar(integer, uuid, jsonb) to service_role;
grant execute on function public.rpc_mantenimiento_preventivo_desactivar(integer, uuid) to service_role;
grant execute on function public.rpc_mantenimiento_preventivo_ejecutar(integer, uuid, uuid, numeric, text, text, timestamptz, uuid, text, jsonb)
  to service_role;
grant execute on function public.rpc_inventario_control_registrar(integer, uuid, jsonb, text, timestamptz, uuid, text, jsonb)
  to service_role;
grant execute on function public.rpc_era_cilindro_guardar(integer, uuid, jsonb) to service_role;
grant execute on function public.rpc_era_recarga_registrar(integer, uuid, numeric, numeric, text, text, timestamptz, uuid, text, jsonb)
  to service_role;
grant execute on function public.fs_verificar_huella(text, text) to service_role;

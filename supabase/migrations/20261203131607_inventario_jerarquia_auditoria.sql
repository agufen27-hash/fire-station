-- =============================================================================
-- Inventario: jerarquía de activos, numeración correlativa y auditoría.
--
--   inventario_ubicaciones      Ubicación principal (Autobomba 1, Depósito...).
--                               `codigo` corto e inmutable una vez usado (A1).
--                               Una ubicación tipo MOVIL tiene su propio activo
--                               VEHICULO, cuyo código QR es el de la ubicación
--                               (A1): escanearlo abre el panel de la unidad.
--   inventario_sububicaciones   Cajón N° 5, Bolso de Trauma... (de UNA ubicación).
--   inventario_cuartel          + ubicacion_id (obligatoria), sububicacion_id,
--                               numero_correlativo y cantidad. Los ítems nuevos
--                               de una ubicación se numeran solos: A1-01, A1-02...
--                               Un número nunca se reutiliza (ni tras una baja).
--                               La columna de texto `ubicacion` se sigue llenando
--                               sola ("Autobomba 1 › Cajón N° 5") para el bot.
--   inventario_auditoria        Cada alta / modificación / baja de ubicaciones,
--                               sub-ubicaciones e ítems: quién, cuándo, antes y
--                               después. Solo se agrega: no admite UPDATE/DELETE.
--
-- Todo el ABM es SOLO ADMIN (misma guarda que el inventario existente). Los
-- controles operativos de guardia (checklists, control de inventario por QR,
-- recargas ERA) NUNCA escriben en estas tablas: no pueden alterar el stock.
--
-- Al aplicar esta migración el inventario estaba vacío, por eso ubicacion_id
-- es obligatoria desde el inicio.
-- =============================================================================

-- -----------------------------------------------------------------------------
-- Utilidades comunes (las usan también las migraciones siguientes)
-- -----------------------------------------------------------------------------

-- Registros con valor jurídico: solo se agregan. La única actualización
-- permitida es completar la huella (de NULL a un valor) sin tocar nada más.
create or replace function public.tg_registro_inmutable()
returns trigger
language plpgsql
set search_path = public
as $$
begin
  if tg_op = 'UPDATE'
     and to_jsonb(old) ? 'huella' and (to_jsonb(old)->>'huella') is null
     and (to_jsonb(old) - 'huella') = (to_jsonb(new) - 'huella') then
    return new;
  end if;
  raise exception 'REGISTRO_INMUTABLE: % de % no está permitido (registro con trazabilidad).', tg_op, tg_table_name
    using errcode = 'insufficient_privilege';
end
$$;

-- Huella SHA-256 de un jsonb (texto canónico de jsonb, en UTC para que la
-- verificación dé lo mismo en cualquier sesión).
create or replace function public.fs_huella(p_contenido jsonb)
returns text
language sql
immutable
set timezone = 'UTC'
as $$
  select encode(sha256(convert_to(p_contenido::text, 'UTF8')), 'hex')
$$;

-- Fecha "de calendario" en el cuartel (la base corre en UTC).
create or replace function public.fs_fecha_cuartel(p_momento timestamptz)
returns date
language sql
stable
as $$
  select (p_momento at time zone 'America/Argentina/Cordoba')::date
$$;

-- El operador de la operación en curso (para la auditoría).
create or replace function public.fs_set_operador(p_operador_id integer)
returns void
language sql
as $$
  select set_config('fs.operador_id', coalesce(p_operador_id::text, ''), true)
$$;

-- El QR admite códigos de 2 caracteres (código de ubicación / móvil: "A1").
alter table public.inventario_cuartel drop constraint inventario_cuartel_codigo_qr_check;
alter table public.inventario_cuartel
  add constraint inventario_cuartel_codigo_qr_check check (codigo_qr ~ '^[A-Z0-9][A-Z0-9-]{1,39}$');

-- -----------------------------------------------------------------------------
-- Ubicaciones y sub-ubicaciones
-- -----------------------------------------------------------------------------
create table public.inventario_ubicaciones (
  id                  uuid primary key default gen_random_uuid(),
  codigo              varchar(6) not null unique check (codigo ~ '^[A-Z][A-Z0-9]{1,5}$'),
  nombre              text not null check (length(trim(nombre)) between 1 and 80),
  tipo                varchar(10) not null default 'MOVIL' check (tipo in ('MOVIL', 'DEPOSITO', 'OTRO')),
  frecuencia_control  varchar(10) not null default 'SEMANAL'
                      check (frecuencia_control in ('DIARIA', 'SEMANAL', 'MENSUAL')),
  orden               integer not null default 100,
  ultimo_correlativo  integer not null default 0 check (ultimo_correlativo >= 0),
  observaciones       text,
  activo              boolean not null default true,
  motivo_baja         text,
  fecha_baja          timestamptz,
  created_at          timestamptz not null default now(),
  updated_at          timestamptz not null default now(),
  creado_por_id       integer references public.personal_cloud(id),
  modificado_por_id   integer references public.personal_cloud(id),
  constraint inventario_ubicacion_baja_coherente check (activo = (fecha_baja is null))
);
comment on table public.inventario_ubicaciones is
  'Ubicaciones principales del inventario (móviles, depósitos). Escritura solo vía RPC (ADMIN).';
create unique index inventario_ubicaciones_nombre_uq on public.inventario_ubicaciones (lower(trim(nombre))) where activo;
create trigger inventario_ubicaciones_updated_at before update on public.inventario_ubicaciones
  for each row execute function public.tg_set_updated_at();

create table public.inventario_sububicaciones (
  id                  uuid primary key default gen_random_uuid(),
  ubicacion_id        uuid not null references public.inventario_ubicaciones(id),
  nombre              text not null check (length(trim(nombre)) between 1 and 80),
  orden               integer not null default 100,
  activo              boolean not null default true,
  motivo_baja         text,
  fecha_baja          timestamptz,
  created_at          timestamptz not null default now(),
  updated_at          timestamptz not null default now(),
  creado_por_id       integer references public.personal_cloud(id),
  modificado_por_id   integer references public.personal_cloud(id),
  constraint inventario_sububicacion_baja_coherente check (activo = (fecha_baja is null)),
  constraint inventario_sububicacion_de_ubicacion unique (id, ubicacion_id)
);
create unique index inventario_sububicaciones_nombre_uq
  on public.inventario_sububicaciones (ubicacion_id, lower(trim(nombre))) where activo;
create trigger inventario_sububicaciones_updated_at before update on public.inventario_sububicaciones
  for each row execute function public.tg_set_updated_at();

-- -----------------------------------------------------------------------------
-- Ítems: posición en la jerarquía, correlativo y cantidad
-- -----------------------------------------------------------------------------
alter table public.inventario_cuartel
  add column ubicacion_id        uuid not null references public.inventario_ubicaciones(id),
  add column sububicacion_id     uuid,
  add column numero_correlativo  integer check (numero_correlativo >= 0),
  add column cantidad            integer not null default 1 check (cantidad between 0 and 100000),
  add constraint inventario_sububicacion_coherente
    foreign key (sububicacion_id, ubicacion_id)
    references public.inventario_sububicaciones (id, ubicacion_id);
create unique index inventario_correlativo_uq on public.inventario_cuartel (ubicacion_id, numero_correlativo);
create index inventario_ubicacion_id_idx on public.inventario_cuartel (ubicacion_id) where activo;
create index inventario_sububicacion_id_idx on public.inventario_cuartel (sububicacion_id) where activo;
-- (El activo VEHICULO de un móvil es su correlativo 0: código = código de la
-- ubicación. El índice de arriba ya garantiza que haya uno solo por ubicación.)

-- La columna de texto `ubicacion` (la lee el bot) se deriva de la jerarquía.
create or replace function public.tg_inventario_ubicacion_texto()
returns trigger
language plpgsql
set search_path = public
as $$
begin
  select u.nombre || coalesce(' › ' || s.nombre, '')
    into new.ubicacion
    from public.inventario_ubicaciones u
    left join public.inventario_sububicaciones s on s.id = new.sububicacion_id
   where u.id = new.ubicacion_id;
  return new;
end
$$;
create trigger inventario_ubicacion_texto before insert or update of ubicacion_id, sububicacion_id, ubicacion
  on public.inventario_cuartel for each row execute function public.tg_inventario_ubicacion_texto();

-- Renombrar una ubicación / sub-ubicación actualiza el texto de sus ítems.
create or replace function public.tg_inventario_renombrar_ubicacion()
returns trigger
language plpgsql
set search_path = public
as $$
begin
  if new.nombre is distinct from old.nombre then
    if tg_table_name = 'inventario_ubicaciones' then
      update public.inventario_cuartel set ubicacion = ubicacion where ubicacion_id = new.id;
    else
      update public.inventario_cuartel set ubicacion = ubicacion where sububicacion_id = new.id;
    end if;
  end if;
  return new;
end
$$;
create trigger inventario_ubicaciones_renombrar after update of nombre on public.inventario_ubicaciones
  for each row execute function public.tg_inventario_renombrar_ubicacion();
create trigger inventario_sububicaciones_renombrar after update of nombre on public.inventario_sububicaciones
  for each row execute function public.tg_inventario_renombrar_ubicacion();

-- Nunca se borra físicamente un activo, una ubicación ni una sub-ubicación.
create or replace function public.tg_inventario_sin_borrado()
returns trigger
language plpgsql
as $$
begin
  raise exception 'REGISTRO_INMUTABLE: el inventario usa baja lógica; no se borran filas de %.', tg_table_name
    using errcode = 'insufficient_privilege';
end
$$;
create trigger inventario_cuartel_sin_borrado before delete on public.inventario_cuartel
  for each row execute function public.tg_inventario_sin_borrado();
create trigger inventario_ubicaciones_sin_borrado before delete on public.inventario_ubicaciones
  for each row execute function public.tg_inventario_sin_borrado();
create trigger inventario_sububicaciones_sin_borrado before delete on public.inventario_sububicaciones
  for each row execute function public.tg_inventario_sin_borrado();

-- -----------------------------------------------------------------------------
-- Auditoría
-- -----------------------------------------------------------------------------
create table public.inventario_auditoria (
  id            bigint generated always as identity primary key,
  tabla         varchar(40) not null,
  registro_id   uuid not null,
  operacion     varchar(12) not null check (operacion in ('ALTA', 'MODIFICACION', 'BAJA')),
  operador_id   integer references public.personal_cloud(id),
  fecha_hora    timestamptz not null default clock_timestamp(),
  cambios       jsonb not null,        -- {"campo": {"antes": ..., "despues": ...}}
  despues       jsonb not null,        -- la fila completa como quedó
  huella        text
);
create index inventario_auditoria_registro_idx on public.inventario_auditoria (registro_id, fecha_hora desc);
create index inventario_auditoria_fecha_idx on public.inventario_auditoria (fecha_hora desc);
create trigger inventario_auditoria_inmutable before update or delete on public.inventario_auditoria
  for each row execute function public.tg_registro_inmutable();

create or replace function public.tg_inventario_auditar()
returns trigger
language plpgsql
security definer
set search_path = public
set timezone = 'UTC'
as $$
declare
  v_old      jsonb := case when tg_op = 'UPDATE' then to_jsonb(old) else '{}'::jsonb end;
  v_new      jsonb := to_jsonb(new);
  v_cambios  jsonb;
  v_op       text;
  v_operador integer := coalesce(nullif(current_setting('fs.operador_id', true), '')::integer,
                                 (v_new->>'modificado_por_id')::integer);
begin
  select coalesce(jsonb_object_agg(k, jsonb_build_object('antes', v_old->k, 'despues', v_new->k)), '{}'::jsonb)
    into v_cambios
    from jsonb_object_keys(v_new) k
   where k not in ('updated_at') and (v_old->k) is distinct from (v_new->k);
  if tg_op = 'UPDATE' and v_cambios = '{}'::jsonb then
    return new;
  end if;
  v_op := case
            when tg_op = 'INSERT' then 'ALTA'
            when (v_old->>'activo')::boolean and not (v_new->>'activo')::boolean then 'BAJA'
            else 'MODIFICACION' end;
  insert into public.inventario_auditoria (tabla, registro_id, operacion, operador_id, cambios, despues, huella)
  values (tg_table_name, coalesce(v_new->>'id', v_new->>'item_id')::uuid, v_op, v_operador, v_cambios, v_new,
          public.fs_huella(jsonb_build_object('tabla', tg_table_name, 'operacion', v_op, 'operador', v_operador,
                                              'cambios', v_cambios, 'despues', v_new)));
  return new;
end
$$;
create trigger inventario_cuartel_auditar after insert or update on public.inventario_cuartel
  for each row execute function public.tg_inventario_auditar();
create trigger inventario_ubicaciones_auditar after insert or update on public.inventario_ubicaciones
  for each row execute function public.tg_inventario_auditar();
create trigger inventario_sububicaciones_auditar after insert or update on public.inventario_sububicaciones
  for each row execute function public.tg_inventario_auditar();

-- -----------------------------------------------------------------------------
-- Numeración correlativa
-- -----------------------------------------------------------------------------
create or replace function public.inventario_formato_codigo(p_codigo_ubicacion text, p_numero integer)
returns text
language sql
immutable
as $$
  select case when p_numero = 0 then p_codigo_ubicacion
              else p_codigo_ubicacion || '-' || lpad(p_numero::text, greatest(2, length(p_numero::text)), '0') end
$$;

-- Próximo número libre de la ubicación (bloquea la fila: dos altas
-- simultáneas no reciben el mismo número). Salta códigos ya usados a mano.
create or replace function public.inventario_siguiente_correlativo(p_ubicacion_id uuid, out numero integer, out codigo text)
language plpgsql
security definer
set search_path = public
as $$
declare
  v_ubic public.inventario_ubicaciones;
begin
  select * into v_ubic from public.inventario_ubicaciones where id = p_ubicacion_id for update;
  numero := v_ubic.ultimo_correlativo;
  loop
    numero := numero + 1;
    codigo := public.inventario_formato_codigo(v_ubic.codigo, numero);
    exit when not exists (select 1 from public.inventario_cuartel where codigo_qr = codigo);
  end loop;
  update public.inventario_ubicaciones set ultimo_correlativo = numero where id = p_ubicacion_id;
end
$$;

-- -----------------------------------------------------------------------------
-- RPC: ubicaciones (solo ADMIN)
-- p_datos: {codigo, nombre, tipo, frecuencia_control, orden, observaciones,
--           vehiculo: {nombre, marca_modelo, numero_serie}}   (vehiculo: solo MOVIL)
-- -----------------------------------------------------------------------------
create or replace function public.rpc_inventario_ubicacion_guardar(p_operador_id integer, p_id uuid, p_datos jsonb)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_motivo  text := public.inventario_operador_motivo(p_operador_id);
  v_codigo  text := upper(trim(coalesce(p_datos->>'codigo', '')));
  v_tipo    text := coalesce(nullif(p_datos->>'tipo', ''), 'MOVIL');
  v_fila    public.inventario_ubicaciones;
  v_vehic   jsonb := coalesce(p_datos->'vehiculo', '{}'::jsonb);
begin
  if v_motivo is not null then
    return jsonb_build_object('ok', false, 'motivo', v_motivo);
  end if;
  if length(trim(coalesce(p_datos->>'nombre', ''))) = 0 or (p_id is null and v_codigo = '') then
    return jsonb_build_object('ok', false, 'motivo', 'DATOS_INCOMPLETOS');
  end if;
  perform public.fs_set_operador(p_operador_id);

  if p_id is null then
    insert into public.inventario_ubicaciones
      (codigo, nombre, tipo, frecuencia_control, orden, observaciones, creado_por_id, modificado_por_id)
    values
      (v_codigo, trim(p_datos->>'nombre'), v_tipo,
       coalesce(nullif(p_datos->>'frecuencia_control', ''), 'SEMANAL'),
       coalesce(nullif(p_datos->>'orden', '')::integer, 100),
       nullif(trim(coalesce(p_datos->>'observaciones', '')), ''), p_operador_id, p_operador_id)
    returning * into v_fila;
  else
    select * into v_fila from public.inventario_ubicaciones where id = p_id and activo for update;
    if not found then
      return jsonb_build_object('ok', false, 'motivo', 'UBICACION_INEXISTENTE');
    end if;
    if v_codigo <> '' and v_codigo <> v_fila.codigo
       and (v_fila.ultimo_correlativo > 0 or exists (select 1 from public.inventario_cuartel where ubicacion_id = p_id)) then
      return jsonb_build_object('ok', false, 'motivo', 'CODIGO_EN_USO');
    end if;
    if v_tipo <> v_fila.tipo and exists (select 1 from public.inventario_cuartel
                                          where ubicacion_id = p_id and numero_correlativo = 0) then
      return jsonb_build_object('ok', false, 'motivo', 'TIPO_CON_VEHICULO');
    end if;
    update public.inventario_ubicaciones set
      codigo             = coalesce(nullif(v_codigo, ''), codigo),
      nombre             = trim(p_datos->>'nombre'),
      tipo               = v_tipo,
      frecuencia_control = coalesce(nullif(p_datos->>'frecuencia_control', ''), frecuencia_control),
      orden              = coalesce(nullif(p_datos->>'orden', '')::integer, orden),
      observaciones      = nullif(trim(coalesce(p_datos->>'observaciones', '')), ''),
      modificado_por_id  = p_operador_id
    where id = p_id
    returning * into v_fila;
  end if;

  -- El activo VEHICULO del móvil (correlativo 0, mismo código QR que la ubicación).
  if v_fila.tipo = 'MOVIL' then
    if exists (select 1 from public.inventario_cuartel where ubicacion_id = v_fila.id and numero_correlativo = 0) then
      update public.inventario_cuartel set
        nombre            = coalesce(nullif(trim(coalesce(v_vehic->>'nombre', '')), ''), v_fila.nombre),
        marca_modelo      = case when v_vehic ? 'marca_modelo'
                                 then nullif(trim(coalesce(v_vehic->>'marca_modelo', '')), '') else marca_modelo end,
        numero_serie      = case when v_vehic ? 'numero_serie'
                                 then nullif(trim(coalesce(v_vehic->>'numero_serie', '')), '') else numero_serie end,
        modificado_por_id = p_operador_id
      where ubicacion_id = v_fila.id and numero_correlativo = 0 and activo;
    else
      insert into public.inventario_cuartel
        (codigo_qr, nombre, categoria, ubicacion, ubicacion_id, numero_correlativo, marca_modelo, numero_serie,
         creado_por_id, modificado_por_id)
      values
        (v_fila.codigo, coalesce(nullif(trim(coalesce(v_vehic->>'nombre', '')), ''), v_fila.nombre), 'VEHICULO',
         v_fila.nombre, v_fila.id, 0,
         nullif(trim(coalesce(v_vehic->>'marca_modelo', '')), ''), nullif(trim(coalesce(v_vehic->>'numero_serie', '')), ''),
         p_operador_id, p_operador_id);
    end if;
  end if;
  return jsonb_build_object('ok', true, 'ubicacion', to_jsonb(v_fila));
exception
  when unique_violation then
    return jsonb_build_object('ok', false, 'motivo', 'UBICACION_DUPLICADA', 'detalle', sqlerrm);
  when check_violation or string_data_right_truncation or invalid_text_representation then
    return jsonb_build_object('ok', false, 'motivo', 'DATOS_INVALIDOS', 'detalle', sqlerrm);
end
$$;

create or replace function public.rpc_inventario_ubicacion_baja(p_operador_id integer, p_id uuid, p_motivo text)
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
  if length(trim(coalesce(p_motivo, ''))) = 0 then
    return jsonb_build_object('ok', false, 'motivo', 'FALTA_MOTIVO_BAJA');
  end if;
  -- El vehículo propio del móvil se da de baja junto con la ubicación; cualquier
  -- otro ítem activo tiene que moverse o darse de baja antes.
  if exists (select 1 from public.inventario_cuartel
              where ubicacion_id = p_id and activo and numero_correlativo is distinct from 0)
     or exists (select 1 from public.inventario_sububicaciones where ubicacion_id = p_id and activo) then
    return jsonb_build_object('ok', false, 'motivo', 'TIENE_ITEMS_ACTIVOS');
  end if;
  perform public.fs_set_operador(p_operador_id);
  update public.inventario_cuartel
     set activo = false, fecha_baja = now(), motivo_baja = trim(p_motivo), modificado_por_id = p_operador_id
   where ubicacion_id = p_id and numero_correlativo = 0 and activo;
  update public.inventario_ubicaciones
     set activo = false, fecha_baja = now(), motivo_baja = trim(p_motivo), modificado_por_id = p_operador_id
   where id = p_id and activo;
  if not found then
    return jsonb_build_object('ok', false, 'motivo', 'UBICACION_INEXISTENTE');
  end if;
  return jsonb_build_object('ok', true, 'id', p_id);
end
$$;

-- -----------------------------------------------------------------------------
-- RPC: sub-ubicaciones (solo ADMIN). p_datos: {ubicacion_id, nombre, orden}
-- -----------------------------------------------------------------------------
create or replace function public.rpc_inventario_sububicacion_guardar(p_operador_id integer, p_id uuid, p_datos jsonb)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_motivo text := public.inventario_operador_motivo(p_operador_id);
  v_ubic   uuid := nullif(p_datos->>'ubicacion_id', '')::uuid;
  v_fila   public.inventario_sububicaciones;
begin
  if v_motivo is not null then
    return jsonb_build_object('ok', false, 'motivo', v_motivo);
  end if;
  if length(trim(coalesce(p_datos->>'nombre', ''))) = 0 or (p_id is null and v_ubic is null) then
    return jsonb_build_object('ok', false, 'motivo', 'DATOS_INCOMPLETOS');
  end if;
  perform public.fs_set_operador(p_operador_id);
  if p_id is null then
    if not exists (select 1 from public.inventario_ubicaciones where id = v_ubic and activo) then
      return jsonb_build_object('ok', false, 'motivo', 'UBICACION_INEXISTENTE');
    end if;
    insert into public.inventario_sububicaciones (ubicacion_id, nombre, orden, creado_por_id, modificado_por_id)
    values (v_ubic, trim(p_datos->>'nombre'), coalesce(nullif(p_datos->>'orden', '')::integer, 100),
            p_operador_id, p_operador_id)
    returning * into v_fila;
  else
    -- La sub-ubicación no cambia de ubicación (sus ítems quedarían incoherentes).
    update public.inventario_sububicaciones set
      nombre = trim(p_datos->>'nombre'),
      orden = coalesce(nullif(p_datos->>'orden', '')::integer, orden),
      modificado_por_id = p_operador_id
    where id = p_id and activo
    returning * into v_fila;
    if not found then
      return jsonb_build_object('ok', false, 'motivo', 'SUBUBICACION_INEXISTENTE');
    end if;
  end if;
  return jsonb_build_object('ok', true, 'sububicacion', to_jsonb(v_fila));
exception
  when unique_violation then
    return jsonb_build_object('ok', false, 'motivo', 'SUBUBICACION_DUPLICADA');
  when check_violation or string_data_right_truncation or invalid_text_representation then
    return jsonb_build_object('ok', false, 'motivo', 'DATOS_INVALIDOS', 'detalle', sqlerrm);
end
$$;

create or replace function public.rpc_inventario_sububicacion_baja(p_operador_id integer, p_id uuid, p_motivo text)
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
  if length(trim(coalesce(p_motivo, ''))) = 0 then
    return jsonb_build_object('ok', false, 'motivo', 'FALTA_MOTIVO_BAJA');
  end if;
  if exists (select 1 from public.inventario_cuartel where sububicacion_id = p_id and activo) then
    return jsonb_build_object('ok', false, 'motivo', 'TIENE_ITEMS_ACTIVOS');
  end if;
  perform public.fs_set_operador(p_operador_id);
  update public.inventario_sububicaciones
     set activo = false, fecha_baja = now(), motivo_baja = trim(p_motivo), modificado_por_id = p_operador_id
   where id = p_id and activo;
  if not found then
    return jsonb_build_object('ok', false, 'motivo', 'SUBUBICACION_INEXISTENTE');
  end if;
  return jsonb_build_object('ok', true, 'id', p_id);
end
$$;

-- -----------------------------------------------------------------------------
-- RPC: ítems (reemplaza la versión anterior, misma firma)
-- p_datos: {nombre, categoria, ubicacion_id, sububicacion_id, cantidad, estado,
--           marca_modelo, numero_serie, observaciones, codigo_qr (opcional:
--           vacío = correlativo automático), conservar_codigo (al mover)}
-- -----------------------------------------------------------------------------
create or replace function public.rpc_inventario_guardar(p_operador_id integer, p_id uuid, p_datos jsonb)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_motivo  text := public.inventario_operador_motivo(p_operador_id);
  v_codigo  text := nullif(upper(trim(coalesce(p_datos->>'codigo_qr', ''))), '');
  v_ubic    uuid;
  v_sub     uuid;
  v_actual  public.inventario_cuartel;
  v_num     integer;
  v_fila    public.inventario_cuartel;
  v_corr    record;
begin
  if v_motivo is not null then
    return jsonb_build_object('ok', false, 'motivo', v_motivo);
  end if;
  v_ubic := nullif(p_datos->>'ubicacion_id', '')::uuid;
  v_sub  := nullif(p_datos->>'sububicacion_id', '')::uuid;
  if length(trim(coalesce(p_datos->>'nombre', ''))) = 0 or coalesce(p_datos->>'categoria', '') = ''
     or (v_ubic is null and v_sub is null) then
    return jsonb_build_object('ok', false, 'motivo', 'DATOS_INCOMPLETOS');
  end if;
  if v_sub is not null then
    select ubicacion_id into v_ubic from public.inventario_sububicaciones
     where id = v_sub and activo and (v_ubic is null or ubicacion_id = v_ubic);
    if not found then
      return jsonb_build_object('ok', false, 'motivo', 'SUBUBICACION_INEXISTENTE');
    end if;
  end if;
  if not exists (select 1 from public.inventario_ubicaciones where id = v_ubic and activo) then
    return jsonb_build_object('ok', false, 'motivo', 'UBICACION_INEXISTENTE');
  end if;
  perform public.fs_set_operador(p_operador_id);

  if p_id is null then
    if v_codigo is null then
      select * into v_corr from public.inventario_siguiente_correlativo(v_ubic);
      v_num := v_corr.numero;
      v_codigo := v_corr.codigo;
    end if;
    insert into public.inventario_cuartel
      (codigo_qr, nombre, categoria, ubicacion, ubicacion_id, sububicacion_id, numero_correlativo, cantidad,
       estado, marca_modelo, numero_serie, observaciones, creado_por_id, modificado_por_id)
    values
      (v_codigo, trim(p_datos->>'nombre'), p_datos->>'categoria', '-', v_ubic, v_sub, v_num,
       coalesce(nullif(p_datos->>'cantidad', '')::integer, 1),
       coalesce(nullif(p_datos->>'estado', ''), 'OPERATIVO'),
       nullif(trim(coalesce(p_datos->>'marca_modelo', '')), ''),
       nullif(trim(coalesce(p_datos->>'numero_serie', '')), ''),
       nullif(trim(coalesce(p_datos->>'observaciones', '')), ''),
       p_operador_id, p_operador_id)
    returning * into v_fila;
  else
    select * into v_actual from public.inventario_cuartel where id = p_id and activo for update;
    if not found then
      return jsonb_build_object('ok', false, 'motivo', 'ITEM_INEXISTENTE_O_DADO_DE_BAJA');
    end if;
    if v_actual.numero_correlativo = 0 and v_ubic <> v_actual.ubicacion_id then
      return jsonb_build_object('ok', false, 'motivo', 'VEHICULO_NO_SE_MUEVE');
    end if;
    v_num := v_actual.numero_correlativo;
    -- Mover a otra ubicación renumera (A1-07 -> A2-03) salvo que se pida
    -- conservar el código (etiqueta ya pegada). El código viejo queda en la auditoría.
    if v_ubic <> v_actual.ubicacion_id then
      if coalesce((p_datos->>'conservar_codigo')::boolean, false) or v_codigo is not null then
        v_num := null;
      else
        select * into v_corr from public.inventario_siguiente_correlativo(v_ubic);
        v_num := v_corr.numero;
        v_codigo := v_corr.codigo;
      end if;
    end if;
    update public.inventario_cuartel set
      codigo_qr          = coalesce(v_codigo, codigo_qr),
      nombre             = trim(p_datos->>'nombre'),
      categoria          = case when numero_correlativo = 0 then categoria else p_datos->>'categoria' end,
      ubicacion_id       = v_ubic,
      sububicacion_id    = v_sub,
      numero_correlativo = v_num,
      cantidad           = coalesce(nullif(p_datos->>'cantidad', '')::integer, cantidad),
      estado             = coalesce(nullif(p_datos->>'estado', ''), estado),
      marca_modelo       = nullif(trim(coalesce(p_datos->>'marca_modelo', '')), ''),
      numero_serie       = nullif(trim(coalesce(p_datos->>'numero_serie', '')), ''),
      observaciones      = nullif(trim(coalesce(p_datos->>'observaciones', '')), ''),
      modificado_por_id  = p_operador_id
    where id = p_id
    returning * into v_fila;
  end if;
  return jsonb_build_object('ok', true, 'item', to_jsonb(v_fila));
exception
  when unique_violation then
    return jsonb_build_object('ok', false, 'motivo', 'CODIGO_QR_DUPLICADO');
  when check_violation or string_data_right_truncation or invalid_text_representation or foreign_key_violation then
    return jsonb_build_object('ok', false, 'motivo', 'DATOS_INVALIDOS', 'detalle', sqlerrm);
end
$$;

-- Baja de un ítem (reemplaza la anterior): el vehículo de un móvil se da de
-- baja con su ubicación, no suelto.
create or replace function public.rpc_inventario_baja(p_operador_id integer, p_id uuid, p_motivo text)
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
  if length(trim(coalesce(p_motivo, ''))) = 0 then
    return jsonb_build_object('ok', false, 'motivo', 'FALTA_MOTIVO_BAJA');
  end if;
  if exists (select 1 from public.inventario_cuartel where id = p_id and numero_correlativo = 0 and activo) then
    return jsonb_build_object('ok', false, 'motivo', 'VEHICULO_BAJA_CON_UBICACION');
  end if;
  perform public.fs_set_operador(p_operador_id);
  update public.inventario_cuartel
     set activo = false, fecha_baja = now(), motivo_baja = trim(p_motivo), modificado_por_id = p_operador_id
   where id = p_id and activo;
  if not found then
    return jsonb_build_object('ok', false, 'motivo', 'ITEM_INEXISTENTE_O_DADO_DE_BAJA');
  end if;
  return jsonb_build_object('ok', true, 'id', p_id);
end
$$;

-- -----------------------------------------------------------------------------
-- Vistas
-- -----------------------------------------------------------------------------
drop view public.vw_inventario_cuartel;
create view public.vw_inventario_cuartel
with (security_invoker = true) as
select i.*,
       public.nombre_legible(c.nombre_completo) as creado_por,
       public.nombre_legible(m.nombre_completo) as modificado_por,
       u.codigo  as ubicacion_codigo,
       u.nombre  as ubicacion_nombre,
       u.tipo    as ubicacion_tipo,
       u.orden   as ubicacion_orden,
       s.nombre  as sububicacion_nombre,
       s.orden   as sububicacion_orden
from public.inventario_cuartel i
join public.inventario_ubicaciones u on u.id = i.ubicacion_id
left join public.inventario_sububicaciones s on s.id = i.sububicacion_id
left join public.personal_cloud c on c.id = i.creado_por_id
left join public.personal_cloud m on m.id = i.modificado_por_id;

create view public.vw_inventario_ubicaciones
with (security_invoker = true) as
select u.*,
       v.id         as vehiculo_item_id,
       v.estado     as vehiculo_estado,
       (select count(*) from public.inventario_cuartel i
         where i.ubicacion_id = u.id and i.activo and i.numero_correlativo is distinct from 0)::integer as items_activos,
       (select count(*) from public.inventario_sububicaciones s where s.ubicacion_id = u.id and s.activo)::integer
                    as sububicaciones_activas
from public.inventario_ubicaciones u
left join public.inventario_cuartel v on v.ubicacion_id = u.id and v.numero_correlativo = 0 and v.activo;

create view public.vw_inventario_auditoria
with (security_invoker = true) as
select a.*, public.nombre_legible(p.nombre_completo) as operador, p.legajo as operador_legajo
from public.inventario_auditoria a
left join public.personal_cloud p on p.id = a.operador_id;

-- -----------------------------------------------------------------------------
-- Permisos (mismo esquema que el resto: solo service_role, escritura vía RPC)
-- -----------------------------------------------------------------------------
alter table public.inventario_ubicaciones enable row level security;
alter table public.inventario_sububicaciones enable row level security;
alter table public.inventario_auditoria enable row level security;
revoke all on public.inventario_ubicaciones, public.inventario_sububicaciones, public.inventario_auditoria
  from anon, authenticated, service_role;
grant select on public.inventario_ubicaciones, public.inventario_sububicaciones, public.inventario_auditoria
  to service_role;
grant select on public.vw_inventario_cuartel, public.vw_inventario_ubicaciones, public.vw_inventario_auditoria
  to service_role;
revoke all on public.vw_inventario_cuartel, public.vw_inventario_ubicaciones, public.vw_inventario_auditoria
  from anon, authenticated;

revoke all on function public.fs_set_operador(integer) from public, anon, authenticated;
revoke all on function public.inventario_siguiente_correlativo(uuid) from public, anon, authenticated;
revoke all on function public.rpc_inventario_ubicacion_guardar(integer, uuid, jsonb) from public, anon, authenticated;
revoke all on function public.rpc_inventario_ubicacion_baja(integer, uuid, text) from public, anon, authenticated;
revoke all on function public.rpc_inventario_sububicacion_guardar(integer, uuid, jsonb) from public, anon, authenticated;
revoke all on function public.rpc_inventario_sububicacion_baja(integer, uuid, text) from public, anon, authenticated;
revoke all on function public.rpc_inventario_guardar(integer, uuid, jsonb) from public, anon, authenticated;
revoke all on function public.rpc_inventario_baja(integer, uuid, text) from public, anon, authenticated;
grant execute on function public.rpc_inventario_ubicacion_guardar(integer, uuid, jsonb) to service_role;
grant execute on function public.rpc_inventario_ubicacion_baja(integer, uuid, text) to service_role;
grant execute on function public.rpc_inventario_sububicacion_guardar(integer, uuid, jsonb) to service_role;
grant execute on function public.rpc_inventario_sububicacion_baja(integer, uuid, text) to service_role;
grant execute on function public.rpc_inventario_guardar(integer, uuid, jsonb) to service_role;
grant execute on function public.rpc_inventario_baja(integer, uuid, text) to service_role;

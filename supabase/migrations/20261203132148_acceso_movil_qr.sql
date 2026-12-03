-- =============================================================================
-- Acceso desde el celular (página web móvil + Edge Function `fs-movil`).
--
--   * personal_cloud.pin_hash: el mismo hash PBKDF2-SHA256 "salt$hash" del PIN
--     personal que ya usa la app de escritorio (app/core/security.py). Lo sube
--     la sincronización del padrón; el PIN en claro nunca sale de la PC. La
--     Edge Function lo verifica (WebCrypto) y rechaza el PIN de fábrica.
--   * Ingreso con LEGAJO + PIN -> sesión (token aleatorio; en la base solo su
--     SHA-256). Vence a las 12 h o tras 2 h sin uso. Cada FIRMA (checklist,
--     control, lectura, recarga) vuelve a pedir el PIN.
--   * Freno a la fuerza bruta: 5 PIN errados de un legajo en 15 min, o 20
--     desde una misma IP, bloquean el ingreso 15 min. Todo intento queda
--     registrado (movil_intentos).
--   * fs_panel_qr(código): lo que muestra el celular al escanear un QR (móvil,
--     cilindro ERA, ítem o ubicación). fs_control_planilla(ubicación): la
--     planilla del control de inventario agrupada por sub-ubicación.
-- =============================================================================

alter table public.personal_cloud add column if not exists pin_hash varchar(255);

create table public.movil_sesiones (
  token_hash     char(64) primary key,              -- sha256 hex del token
  personal_id    integer not null references public.personal_cloud(id),
  creada_at      timestamptz not null default now(),
  expira_at      timestamptz not null,
  ultimo_uso_at  timestamptz not null default now(),
  cerrada_at     timestamptz,
  ip             text,
  dispositivo    text
);
create index movil_sesiones_personal_idx on public.movil_sesiones (personal_id);

create table public.movil_intentos (
  id            bigint generated always as identity primary key,
  legajo        varchar(20),
  personal_id   integer references public.personal_cloud(id),
  ip            text,
  dispositivo   text,
  exito         boolean not null,
  motivo        varchar(40),
  fecha_hora    timestamptz not null default now()
);
create index movil_intentos_legajo_idx on public.movil_intentos (legajo, fecha_hora desc);
create index movil_intentos_ip_idx on public.movil_intentos (ip, fecha_hora desc);
create trigger movil_intentos_inmutable before update or delete on public.movil_intentos
  for each row execute function public.tg_registro_inmutable();

alter table public.movil_sesiones enable row level security;
alter table public.movil_intentos enable row level security;
revoke all on public.movil_sesiones, public.movil_intentos from anon, authenticated, service_role;

-- -----------------------------------------------------------------------------
-- Credencial para verificar el PIN (la verificación PBKDF2 la hace la función)
-- -----------------------------------------------------------------------------
create or replace function public.movil_credencial(p_legajo text, p_ip text)
returns jsonb
language plpgsql
stable
security definer
set search_path = public
as $$
declare
  v_legajo  text := upper(trim(coalesce(p_legajo, '')));
  v_p       record;
  v_hasta   timestamptz;
begin
  -- Bloqueos (antes de revelar si el legajo existe)
  select max(fecha_hora) + interval '15 minutes' into v_hasta
    from (select fecha_hora from public.movil_intentos
           where legajo = v_legajo and not exito and fecha_hora > now() - interval '15 minutes'
           order by fecha_hora desc limit 5) f
   having count(*) >= 5;
  if v_hasta is null and p_ip is not null then
    select max(fecha_hora) + interval '15 minutes' into v_hasta
      from (select fecha_hora from public.movil_intentos
             where ip = p_ip and not exito and fecha_hora > now() - interval '15 minutes'
             order by fecha_hora desc limit 20) f
     having count(*) >= 20;
  end if;
  if v_hasta is not null then
    return jsonb_build_object('ok', false, 'motivo', 'BLOQUEADO', 'hasta', v_hasta);
  end if;

  select id, legajo, public.nombre_legible(nombre_completo) as nombre, rol, activo, pin_hash into v_p
    from public.personal_cloud where upper(trim(legajo)) = v_legajo
   order by activo desc limit 1;
  if not found or not v_p.activo then
    return jsonb_build_object('ok', false, 'motivo', 'CREDENCIALES_INVALIDAS');
  end if;
  if v_p.pin_hash is null then
    return jsonb_build_object('ok', false, 'motivo', 'SIN_PIN_SINCRONIZADO', 'personal_id', v_p.id);
  end if;
  return jsonb_build_object('ok', true, 'personal_id', v_p.id, 'legajo', v_p.legajo, 'nombre', v_p.nombre,
                            'rol', v_p.rol, 'pin_hash', v_p.pin_hash);
end
$$;

create or replace function public.movil_registrar_intento(
  p_legajo text, p_personal_id integer, p_ip text, p_dispositivo text, p_exito boolean, p_motivo text)
returns void
language sql
security definer
set search_path = public
as $$
  insert into public.movil_intentos (legajo, personal_id, ip, dispositivo, exito, motivo)
  values (left(upper(trim(coalesce(p_legajo, ''))), 20), p_personal_id, left(p_ip, 64), left(p_dispositivo, 200),
          p_exito, left(p_motivo, 40))
$$;

-- -----------------------------------------------------------------------------
-- Sesiones
-- -----------------------------------------------------------------------------
create or replace function public.movil_sesion_crear(
  p_personal_id integer, p_token_hash text, p_ip text, p_dispositivo text)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v_expira timestamptz := now() + interval '12 hours';
begin
  if p_token_hash !~ '^[0-9a-f]{64}$' then
    return jsonb_build_object('ok', false, 'motivo', 'TOKEN_INVALIDO');
  end if;
  insert into public.movil_sesiones (token_hash, personal_id, expira_at, ip, dispositivo)
  values (p_token_hash, p_personal_id, v_expira, left(p_ip, 64), left(p_dispositivo, 200));
  return jsonb_build_object('ok', true, 'expira_at', v_expira);
end
$$;

create or replace function public.movil_sesion_validar(p_token_hash text)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  v record;
begin
  select s.token_hash, s.personal_id, p.legajo, public.nombre_legible(p.nombre_completo) as nombre, p.rol
    into v
    from public.movil_sesiones s
    join public.personal_cloud p on p.id = s.personal_id
   where s.token_hash = p_token_hash and s.cerrada_at is null and s.expira_at > now()
     and s.ultimo_uso_at > now() - interval '2 hours' and p.activo;
  if not found then
    return jsonb_build_object('ok', false, 'motivo', 'SESION_VENCIDA');
  end if;
  update public.movil_sesiones set ultimo_uso_at = now() where token_hash = p_token_hash;
  return jsonb_build_object('ok', true, 'personal_id', v.personal_id, 'legajo', v.legajo, 'nombre', v.nombre,
                            'rol', v.rol);
end
$$;

create or replace function public.movil_sesion_cerrar(p_token_hash text)
returns void
language sql
security definer
set search_path = public
as $$
  update public.movil_sesiones set cerrada_at = now() where token_hash = p_token_hash and cerrada_at is null
$$;

-- -----------------------------------------------------------------------------
-- Panel de un código QR
-- -----------------------------------------------------------------------------
create or replace function public.fs_orden_frecuencia(p_frecuencia text)
returns integer
language sql
immutable
as $$
  select case p_frecuencia when 'DIARIA' then 1 when 'SEMANAL' then 2 when 'MENSUAL' then 3 else 9 end
$$;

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
  v_tipo   text;
  v_res    jsonb;
begin
  select * into v_item from public.inventario_cuartel where codigo_qr = v_codigo;
  if not found then
    -- ¿Es el código de una ubicación sin vehículo (depósito)?
    select * into v_ubic from public.inventario_ubicaciones where codigo = v_codigo and activo;
    if not found then
      return jsonb_build_object('ok', false, 'motivo', 'CODIGO_DESCONOCIDO', 'codigo', v_codigo);
    end if;
    return jsonb_build_object(
      'ok', true, 'tipo', 'UBICACION',
      'ubicacion', jsonb_build_object('id', v_ubic.id, 'codigo', v_ubic.codigo, 'nombre', v_ubic.nombre, 'tipo', v_ubic.tipo),
      'control', (select to_jsonb(e) from public.vw_inventario_control_estado e where e.ubicacion_id = v_ubic.id));
  end if;
  if not v_item.activo then
    return jsonb_build_object('ok', false, 'motivo', 'DADO_DE_BAJA', 'codigo', v_codigo, 'nombre', v_item.nombre,
                              'motivo_baja', v_item.motivo_baja);
  end if;

  v_tipo := case when exists (select 1 from public.era_cilindros where item_id = v_item.id) then 'ERA'
                 when v_item.numero_correlativo = 0 then 'MOVIL'
                 else 'ITEM' end;

  v_res := jsonb_build_object(
    'ok', true, 'tipo', v_tipo,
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

-- Planilla del control de inventario de una ubicación.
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
      select jsonb_agg(jsonb_build_object('sububicacion', coalesce(g.sububicacion, 'General'), 'items', g.items)
                       order by g.sububicacion_orden, g.sububicacion nulls first)
        from (select e.sububicacion, e.sububicacion_orden,
                     jsonb_agg(jsonb_build_object(
                       'item_id', e.item_id, 'codigo_qr', e.codigo_qr, 'nombre', e.nombre, 'cantidad', e.cantidad,
                       'estado_item', e.estado, 'ultimo_estado', n.estado, 'ultima_observacion', n.observacion)
                       order by e.numero_correlativo nulls last, e.nombre) as items
                from public.vw_inventario_control_items_esperados e
                left join public.vw_inventario_novedades n on n.item_id = e.item_id
               where e.ubicacion_id = u.id
               group by e.sububicacion, e.sububicacion_orden) g), '[]'::jsonb))
  end
  from (select 1) uno
  left join public.inventario_ubicaciones u on u.id = p_ubicacion_id and u.activo
$$;

-- -----------------------------------------------------------------------------
-- Limpieza: sesiones viejas (los intentos se conservan un año como auditoría)
-- -----------------------------------------------------------------------------
create or replace function public.movil_limpiar()
returns void
language plpgsql
security definer
set search_path = public
as $$
begin
  delete from public.movil_sesiones where expira_at < now() - interval '30 days';
  alter table public.movil_intentos disable trigger movil_intentos_inmutable;
  delete from public.movil_intentos where fecha_hora < now() - interval '365 days';
  alter table public.movil_intentos enable trigger movil_intentos_inmutable;
end
$$;
select cron.schedule('movil-limpiar', '17 4 * * *', 'select public.movil_limpiar()');

-- -----------------------------------------------------------------------------
-- Permisos: solo service_role (la Edge Function y el escritorio)
-- -----------------------------------------------------------------------------
revoke all on function public.movil_credencial(text, text) from public, anon, authenticated;
revoke all on function public.movil_registrar_intento(text, integer, text, text, boolean, text) from public, anon, authenticated;
revoke all on function public.movil_sesion_crear(integer, text, text, text) from public, anon, authenticated;
revoke all on function public.movil_sesion_validar(text) from public, anon, authenticated;
revoke all on function public.movil_sesion_cerrar(text) from public, anon, authenticated;
revoke all on function public.fs_panel_qr(text) from public, anon, authenticated;
revoke all on function public.fs_control_planilla(uuid) from public, anon, authenticated;
revoke all on function public.movil_limpiar() from public, anon, authenticated;
grant execute on function public.movil_credencial(text, text) to service_role;
grant execute on function public.movil_registrar_intento(text, integer, text, text, boolean, text) to service_role;
grant execute on function public.movil_sesion_crear(integer, text, text, text) to service_role;
grant execute on function public.movil_sesion_validar(text) to service_role;
grant execute on function public.movil_sesion_cerrar(text) to service_role;
grant execute on function public.fs_panel_qr(text) to service_role;
grant execute on function public.fs_control_planilla(uuid) to service_role;

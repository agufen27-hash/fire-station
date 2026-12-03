// Reproduce TODAS las migraciones de supabase/migrations en PGlite (Postgres 17 en WASM,
// sin Docker ni Postgres instalado) y corre las pruebas SQL de supabase/tests.
//   cd tools/pglite_migraciones && npm install && npm test
// PostGIS, pg_cron y pg_net no existen en PGlite: se reemplazan por stubs mínimos (las
// migraciones que solo los usan para mapas / tareas programadas igual se validan).
import { PGlite } from "@electric-sql/pglite";
import { pgcrypto } from "@electric-sql/pglite/contrib/pgcrypto";
import fs from "node:fs";
import path from "node:path";

const [dir, ...pruebas] = process.argv.slice(2);
const db = new PGlite({ extensions: { pgcrypto } });

const STUBS = `
create role anon; create role authenticated; create role service_role;
create schema extensions; create schema cron; create schema net;
create extension pgcrypto with schema extensions;
create domain extensions.geography as text;
create function extensions.st_makepoint(double precision, double precision) returns text
  language sql immutable as $$ select format('POINT(%s %s)', $1, $2) $$;
create function extensions.st_setsrid(text, integer) returns text language sql immutable as $$ select $1 $$;
create function extensions.st_distance(text, text) returns double precision language sql immutable as $$ select 0::float8 $$;
create table cron.job (jobid serial primary key, jobname text unique, schedule text, command text);
create function cron.schedule(p_name text, p_sched text, p_cmd text) returns bigint language sql as $$
  insert into cron.job (jobname, schedule, command) values (p_name, p_sched, p_cmd)
  on conflict (jobname) do update set schedule = excluded.schedule, command = excluded.command returning jobid $$;
create function cron.unschedule(p_name text) returns boolean language sql as $$
  delete from cron.job where jobname = p_name returning true $$;
create function net.http_post(url text, body jsonb default '{}', params jsonb default '{}',
  headers jsonb default '{}', timeout_milliseconds int default 1000) returns bigint language sql as $$ select 1::bigint $$;
alter database template1 set search_path = public, extensions;
set search_path = public, extensions;
`;

function preprocesar(sql) {
  return sql
    .replace(/create extension if not exists (postgis|pg_net|pg_cron)[^;]*;/gi, "")
    .replace(/using\s+gist\s*/gi, "")
    .replace(/geography\s*\(\s*point\s*,\s*4326\s*\)/gi, "geography");
}

async function correr(nombre, sql) {
  try {
    await db.exec(sql);
    console.log(`OK   ${nombre}`);
  } catch (e) {
    console.error(`FAIL ${nombre}: ${e.message}`);
    if (e.position) {
      const pos = Number(e.position);
      console.error("  ...", sql.slice(Math.max(0, pos - 300), pos), "<<<AQUI>>>", sql.slice(pos, pos + 120));
    }
    if (e.where) console.error("  where:", e.where);
    process.exit(1);
  }
}

await correr("stubs", STUBS);
await db.exec("set search_path = public, extensions");
const archivos = fs.readdirSync(dir).filter((f) => /^\d{14}_.*\.sql$/.test(f)).sort();
for (const f of archivos) await correr(f, preprocesar(fs.readFileSync(path.join(dir, f), "utf8")));
for (const p of pruebas) {
  // Las pruebas son bloques separados por "-- @@ nombre"; cada bloque corre en su propia transacción.
  const bloques = fs.readFileSync(p, "utf8").split(/^-- @@ /m).filter((b) => b.trim());
  let fallas = 0;
  for (const b of bloques) {
    const [titulo, ...resto] = b.split("\n");
    try {
      await db.exec(resto.join("\n"));
      console.log(`  ✔ ${titulo.trim()}`);
    } catch (e) {
      fallas++;
      console.error(`  ✘ ${titulo.trim()}: ${e.message}${e.where ? "\n      where: " + e.where : ""}`);
    }
  }
  console.log(fallas ? `\n${fallas} PRUEBA(S) FALLARON` : "\nTODAS LAS PRUEBAS PASARON");
  if (fallas) process.exit(1);
}

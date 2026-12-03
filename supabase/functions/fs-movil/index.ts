// =============================================================================
// Fire Station · Edge Function `fs-movil` — API JSON de la página web móvil.
//
// La página (web/movil/index.html) está alojada aparte, como sitio estático:
// las Edge Functions no sirven HTML (lo reescriben a text/plain).
//
//   POST /fs-movil/login      {legajo, pin}            -> {token, nombre, legajo, rol}
//   POST /fs-movil/logout     (x-fs-sesion)
//   GET  /fs-movil/yo         (x-fs-sesion)            -> quién está logueado
//   GET  /fs-movil/qr?c=CODE  (x-fs-sesion)            -> fs_panel_qr
//   GET  /fs-movil/control?u=UUID (x-fs-sesion)        -> fs_control_planilla
//   POST /fs-movil/firmar     (x-fs-sesion) {accion, pin, datos, cliente_id, fecha_hora}
//        accion: CHECKLIST | CONTROL | LECTURA | PREVENTIVO | RECARGA
//
// Firma: cada registro exige otra vez el PIN (además de la sesión). El PIN se
// verifica acá contra personal_cloud.pin_hash (PBKDF2, mismo formato que el
// escritorio) y la RPC recibe operador, origen MOVIL y {metodo LEGAJO_PIN,
// ip, dispositivo}. La base completa legajo/nombre, hora de servidor y huella.
//
// Bloqueos (en la base): 5 PIN errados por legajo o 20 por IP en 15 min.
// El PIN de fábrica (5903) no sirve para el celular: hay que cambiarlo en la PC.
//
// Variables de entorno:
//   SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY   (inyectadas por Supabase)
//   FS_MOVIL_ORIGENES   (opcional) orígenes permitidos para CORS, separados por
//                       coma, ej. "https://usuario.github.io". Sin definir = "*".
//
// Desplegar con verify_jwt = false (la página no tiene un JWT de Supabase; la
// autenticación es legajo + PIN). Ver supabase/config.toml.
// =============================================================================

import { createClient } from "npm:@supabase/supabase-js@2";
import {
  ACCIONES, armarLlamada, cabecerasCors, esPinDeFabrica, generarToken, normalizarCodigo, RE_UUID, sha256Hex,
  verificarPin,
} from "./seguridad.ts";

const supabase = createClient(Deno.env.get("SUPABASE_URL")!, Deno.env.get("SUPABASE_SERVICE_ROLE_KEY")!, {
  auth: { persistSession: false },
});
const ORIGENES = (Deno.env.get("FS_MOVIL_ORIGENES") ?? "*").split(",").map((o) => o.trim()).filter(Boolean);
if (ORIGENES.includes("*")) console.warn("[fs-movil] FS_MOVIL_ORIGENES no definido: CORS abierto a cualquier origen.");
const MAX_CUERPO = 256 * 1024;

type Sesion = { personal_id: number; legajo: string; nombre: string; rol: string };

function responder(req: Request, cuerpo: unknown, estado = 200): Response {
  return new Response(JSON.stringify(cuerpo), {
    status: estado,
    headers: { ...cabecerasCors(req.headers.get("origin"), ORIGENES), "Content-Type": "application/json",
               "Cache-Control": "no-store" },
  });
}

const ipDe = (req: Request) =>
  (req.headers.get("x-forwarded-for") ?? "").split(",")[0].trim() || req.headers.get("cf-connecting-ip") || null;
const dispositivoDe = (req: Request) => (req.headers.get("user-agent") ?? "").slice(0, 200) || null;

async function rpc(nombre: string, params: Record<string, unknown>): Promise<any> {
  const { data, error } = await supabase.rpc(nombre, params);
  if (error) {
    console.error(`[fs-movil] ${nombre}: ${error.code} ${error.message}`);
    throw new Error("ERROR_BASE");
  }
  return data;
}

async function leerJson(req: Request): Promise<Record<string, unknown> | null> {
  const largo = Number(req.headers.get("content-length") ?? "0");
  if (largo > MAX_CUERPO) return null;
  const texto = await req.text();
  if (texto.length > MAX_CUERPO) return null;
  try {
    const j = JSON.parse(texto);
    return j && typeof j === "object" && !Array.isArray(j) ? j : null;
  } catch {
    return null;
  }
}

async function sesionDe(req: Request): Promise<Sesion | null> {
  const token = req.headers.get("x-fs-sesion") ?? "";
  if (token.length < 20 || token.length > 100) return null;
  const r = await rpc("movil_sesion_validar", { p_token_hash: await sha256Hex(token) });
  return r?.ok ? r as Sesion : null;
}

/** Verifica legajo + PIN contra la base, registrando el intento. */
async function comprobarPin(req: Request, legajo: string, pin: string, motivoOk: string):
  Promise<{ ok: true; cred: any } | { ok: false; motivo: string; hasta?: string }> {
  const ip = ipDe(req);
  const cred = await rpc("movil_credencial", { p_legajo: legajo, p_ip: ip });
  if (!cred?.ok) {
    if (cred?.motivo !== "BLOQUEADO") {
      await rpc("movil_registrar_intento", { p_legajo: legajo, p_personal_id: cred?.personal_id ?? null, p_ip: ip,
        p_dispositivo: dispositivoDe(req), p_exito: false, p_motivo: cred?.motivo ?? "ERROR" });
    }
    // Legajo desconocido o inactivo: mismo mensaje que un PIN errado.
    const motivo = cred?.motivo === "CREDENCIALES_INVALIDAS" ? "CREDENCIALES_INVALIDAS" : cred?.motivo ?? "ERROR";
    return { ok: false, motivo, hasta: cred?.hasta };
  }
  const valido = await verificarPin(pin, cred.pin_hash);
  await rpc("movil_registrar_intento", { p_legajo: legajo, p_personal_id: cred.personal_id, p_ip: ip,
    p_dispositivo: dispositivoDe(req), p_exito: valido, p_motivo: valido ? motivoOk : "PIN_INCORRECTO" });
  if (!valido) return { ok: false, motivo: "CREDENCIALES_INVALIDAS" };
  if (esPinDeFabrica(pin)) return { ok: false, motivo: "PIN_DE_FABRICA" };
  return { ok: true, cred };
}

async function login(req: Request): Promise<Response> {
  const cuerpo = await leerJson(req);
  const legajo = typeof cuerpo?.legajo === "string" ? cuerpo.legajo.trim().slice(0, 20) : "";
  const pin = typeof cuerpo?.pin === "string" ? cuerpo.pin.trim() : "";
  if (!legajo || !/^\d{4,10}$/.test(pin)) return responder(req, { ok: false, motivo: "DATOS_INCOMPLETOS" }, 400);
  const r = await comprobarPin(req, legajo, pin, "LOGIN");
  if (!r.ok) return responder(req, r, 401);
  const token = generarToken();
  await rpc("movil_sesion_crear", { p_personal_id: r.cred.personal_id, p_token_hash: await sha256Hex(token),
    p_ip: ipDe(req), p_dispositivo: dispositivoDe(req) });
  return responder(req, { ok: true, token, legajo: r.cred.legajo, nombre: r.cred.nombre, rol: r.cred.rol });
}

async function firmar(req: Request, sesion: Sesion): Promise<Response> {
  const cuerpo = await leerJson(req);
  if (!cuerpo) return responder(req, { ok: false, motivo: "DATOS_INVALIDOS" }, 400);
  const accion = String(cuerpo.accion ?? "");
  if (!ACCIONES.includes(accion as any)) return responder(req, { ok: false, motivo: "ACCION_INVALIDA" }, 400);
  const clienteId = typeof cuerpo.cliente_id === "string" && RE_UUID.test(cuerpo.cliente_id) ? cuerpo.cliente_id : null;
  const fecha = typeof cuerpo.fecha_hora === "string" && !Number.isNaN(Date.parse(cuerpo.fecha_hora))
    ? new Date(cuerpo.fecha_hora).toISOString() : null;
  const llamada = armarLlamada(accion, (cuerpo.datos ?? {}) as Record<string, unknown>,
                               { cliente_id: clienteId, fecha_hora: fecha });
  if ("error" in llamada) return responder(req, { ok: false, motivo: llamada.error }, 400);

  const pin = typeof cuerpo.pin === "string" ? cuerpo.pin.trim() : "";
  const verif = await comprobarPin(req, sesion.legajo, pin, `FIRMA_${accion}`);
  if (!verif.ok) return responder(req, verif, 401);
  if (verif.cred.personal_id !== sesion.personal_id) {
    return responder(req, { ok: false, motivo: "SESION_VENCIDA" }, 401);
  }

  const resultado = await rpc(llamada.rpc, {
    ...llamada.params,
    p_operador_id: sesion.personal_id,
    p_firma: { metodo: "LEGAJO_PIN", ip: ipDe(req), dispositivo: dispositivoDe(req) },
  });
  return responder(req, { ...resultado, firmado_por: { legajo: sesion.legajo, nombre: sesion.nombre } });
}

Deno.serve(async (req: Request) => {
  if (req.method === "OPTIONS") return new Response(null, { status: 204, headers: cabecerasCors(req.headers.get("origin"), ORIGENES) });
  const url = new URL(req.url);
  const ruta = url.pathname.split("/").filter(Boolean).pop() ?? "";
  try {
    if (req.method === "POST" && ruta === "login") return await login(req);

    const sesion = await sesionDe(req);
    if (!sesion) return responder(req, { ok: false, motivo: "SESION_VENCIDA" }, 401);

    if (req.method === "POST" && ruta === "logout") {
      await rpc("movil_sesion_cerrar", { p_token_hash: await sha256Hex(req.headers.get("x-fs-sesion")!) });
      return responder(req, { ok: true });
    }
    if (req.method === "GET" && ruta === "yo") return responder(req, { ok: true, ...sesion });
    if (req.method === "GET" && ruta === "qr") {
      const codigo = normalizarCodigo(url.searchParams.get("c"));
      if (!codigo) return responder(req, { ok: false, motivo: "CODIGO_INVALIDO" }, 400);
      return responder(req, await rpc("fs_panel_qr", { p_codigo: codigo }));
    }
    if (req.method === "GET" && ruta === "control") {
      const u = url.searchParams.get("u") ?? "";
      if (!RE_UUID.test(u)) return responder(req, { ok: false, motivo: "DATOS_INVALIDOS" }, 400);
      return responder(req, await rpc("fs_control_planilla", { p_ubicacion_id: u }));
    }
    if (req.method === "POST" && ruta === "firmar") return await firmar(req, sesion);
    return responder(req, { ok: false, motivo: "RUTA_INEXISTENTE" }, 404);
  } catch (e) {
    console.error("[fs-movil] error:", e instanceof Error ? e.message : e);
    return responder(req, { ok: false, motivo: "ERROR_SERVIDOR" }, 500);
  }
});

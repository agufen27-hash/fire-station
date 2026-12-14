// =============================================================================
// Fire Station · fs-movil · utilidades de seguridad (sin dependencias: corren
// igual en Deno —Edge Function— y en Node —pruebas—).
//
// PIN: mismo formato que la app de escritorio (app/core/security.py):
//   "salt$hash" en hex, PBKDF2-HMAC-SHA256, 100.000 iteraciones, 32 bytes.
// =============================================================================

export const ITERACIONES_PIN = 100_000;
export const PIN_DE_FABRICA = "5903";
const RE_HEX = /^[0-9a-f]+$/;

const enc = new TextEncoder();

export function hexABytes(hex: string): Uint8Array {
  const out = new Uint8Array(hex.length / 2);
  for (let i = 0; i < out.length; i++) out[i] = parseInt(hex.slice(i * 2, i * 2 + 2), 16);
  return out;
}

export function bytesAHex(bytes: Uint8Array): string {
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

/** Comparación en tiempo constante (para cadenas de igual largo esperado). */
export function igualesTiempoConstante(a: string, b: string): boolean {
  const x = enc.encode(a);
  const y = enc.encode(b);
  let dif = x.length ^ y.length;
  for (let i = 0; i < Math.max(x.length, y.length); i++) dif |= (x[i] ?? 0) ^ (y[i] ?? 0);
  return dif === 0;
}

export function esHashPin(valor: string | null | undefined): boolean {
  if (!valor || valor.length <= 10) return false;
  const partes = valor.split("$");
  return partes.length === 2 && partes[0].length > 0 && partes[1].length > 0 &&
    partes[0].length % 2 === 0 && RE_HEX.test(partes[0]) && RE_HEX.test(partes[1]);
}

async function derivar(pin: string, sal: Uint8Array, bytes: number): Promise<Uint8Array> {
  const clave = await crypto.subtle.importKey("raw", enc.encode(pin), "PBKDF2", false, ["deriveBits"]);
  const bits = await crypto.subtle.deriveBits(
    { name: "PBKDF2", hash: "SHA-256", salt: sal, iterations: ITERACIONES_PIN }, clave, bytes * 8);
  return new Uint8Array(bits);
}

/** true si `pin` corresponde al hash "salt$hash" guardado. */
export async function verificarPin(pin: string, almacenado: string | null | undefined): Promise<boolean> {
  if (!esHashPin(almacenado) || typeof pin !== "string" || !/^\d{4,10}$/.test(pin)) return false;
  const [salHex, hashHex] = almacenado!.split("$");
  const calculado = bytesAHex(await derivar(pin, hexABytes(salHex), hashHex.length / 2));
  return igualesTiempoConstante(calculado, hashHex);
}

export function esPinDeFabrica(pin: string): boolean {
  return igualesTiempoConstante(pin ?? "", PIN_DE_FABRICA);
}

/**
 * Lo que se busca en fs_panel_qr: un código de etiqueta (A1, A1-07, A1-S01 = cajón,
 * ERA-001) o la URL que lo trae (?c=…), y si no, un N° de serie tipeado o leído
 * del cilindro ("MSA 778/12" -> "MSA77812": la base compara sin espacios, guiones
 * ni barras, ver fs_clave_serie).
 */
export function codigoParaPanel(texto: string | null | undefined): string | null {
  const limpio = (texto ?? "").trim().toUpperCase();
  if (!limpio) return null;
  if (/[?&#]C=/.test(limpio) || /^HTTPS?:/.test(limpio) || RE_CODIGO.test(limpio)) return normalizarCodigo(limpio);
  if (limpio.length <= 40 && /^[A-Z0-9][A-Z0-9 ./_-]*$/.test(limpio)) {
    const serie = limpio.replace(/[^A-Z0-9]/g, "");
    if (RE_CODIGO.test(serie)) return serie;
  }
  return normalizarCodigo(limpio);
}

/** Token de sesión: 32 bytes aleatorios en base64url. */
export function generarToken(): string {
  const b = crypto.getRandomValues(new Uint8Array(32));
  let s = "";
  for (const x of b) s += String.fromCharCode(x);
  return btoa(s).replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", "");
}

export async function sha256Hex(texto: string): Promise<string> {
  return bytesAHex(new Uint8Array(await crypto.subtle.digest("SHA-256", enc.encode(texto))));
}

export const RE_UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
export const RE_CODIGO = /^[A-Z0-9][A-Z0-9.-]{1,39}$/; // admite "DAF-C1.1"

/** Normaliza un código QR o una URL que lo contenga ("…/movil/?c=A1-01"). */
export function normalizarCodigo(texto: string | null | undefined): string | null {
  const limpio = (texto ?? "").trim().toUpperCase();
  if (!limpio) return null;
  const m = limpio.match(/[?&#]C=([A-Z0-9.-]{2,40})/);
  if (m && RE_CODIGO.test(m[1])) return m[1].replace(/[.-]+$/, "");
  if (RE_CODIGO.test(limpio)) return limpio.replace(/\.+$/, "");
  const candidatos = limpio.split(/[^A-Z0-9.-]+/).map((c) => c.replace(/^[.-]+|[.-]+$/g, ""))
    .filter((c) => RE_CODIGO.test(c));
  return candidatos.length ? candidatos[candidatos.length - 1] : null;
}

/** Cabeceras CORS: `origenes` = lista permitida ("*" = cualquiera). */
export function cabecerasCors(origen: string | null, origenes: string[]): Record<string, string> {
  const permitido = origenes.includes("*") ? "*" : (origen && origenes.includes(origen) ? origen : "");
  const h: Record<string, string> = {
    "Access-Control-Allow-Headers": "content-type, x-fs-sesion",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Max-Age": "86400",
    "Vary": "Origin",
  };
  if (permitido) h["Access-Control-Allow-Origin"] = permitido;
  return h;
}

// --- Validación de lo que se firma ------------------------------------------------

export type Accion = "CHECKLIST" | "CONTROL" | "LECTURA" | "PREVENTIVO" | "RECARGA";
export const ACCIONES: Accion[] = ["CHECKLIST", "CONTROL", "LECTURA", "PREVENTIVO", "RECARGA"];

const texto = (v: unknown, max = 1000): string | null =>
  typeof v === "string" && v.trim() ? v.trim().slice(0, max) : null;
const numero = (v: unknown): number | null => {
  const n = typeof v === "number" ? v : typeof v === "string" && v.trim() ? Number(v.replace(",", ".")) : NaN;
  return Number.isFinite(n) ? n : null;
};
const uuid = (v: unknown): string | null => (typeof v === "string" && RE_UUID.test(v) ? v.toLowerCase() : null);

/**
 * Traduce {accion, datos} del celular a {rpc, params} (sin operador ni firma,
 * que agrega el servidor). Devuelve {error} si los datos no tienen forma válida
 * (las reglas de negocio las vuelve a validar la base).
 */
export function armarLlamada(accion: string, d: Record<string, unknown>, extra: { cliente_id: string | null;
  fecha_hora: string | null }): { rpc: string; params: Record<string, unknown> } | { error: string } {
  const comunes = { p_fecha_hora: extra.fecha_hora, p_cliente_id: extra.cliente_id, p_origen: "MOVIL" };
  switch (accion) {
    case "CHECKLIST": {
      const item = uuid(d.item_id);
      const frec = texto(d.frecuencia, 10);
      if (!item || !frec || !Array.isArray(d.respuestas) || d.respuestas.length > 500) return { error: "DATOS_INVALIDOS" };
      const respuestas = d.respuestas.map((r: any) => ({
        tarea_id: uuid(r?.tarea_id), estado: texto(r?.estado, 10), observacion: texto(r?.observacion) ?? "",
      }));
      if (respuestas.some((r) => !r.tarea_id || !r.estado)) return { error: "DATOS_INVALIDOS" };
      return { rpc: "rpc_mantenimiento_registrar", params: { p_item_id: item, p_frecuencia: frec,
        p_respuestas: respuestas, p_observaciones: texto(d.observaciones) ?? "", ...comunes } };
    }
    case "CONTROL": {
      const ubic = uuid(d.ubicacion_id);
      if (!ubic || !Array.isArray(d.items) || d.items.length > 2000) return { error: "DATOS_INVALIDOS" };
      const items = d.items.map((r: any) => ({
        item_id: uuid(r?.item_id), estado: texto(r?.estado, 10), observacion: texto(r?.observacion) ?? "",
      }));
      if (items.some((r) => !r.item_id || !r.estado)) return { error: "DATOS_INVALIDOS" };
      return { rpc: "rpc_inventario_control_registrar", params: { p_ubicacion_id: ubic, p_items: items,
        p_observaciones: texto(d.observaciones), ...comunes } };
    }
    case "LECTURA": {
      const item = uuid(d.item_id);
      const valor = numero(d.valor);
      const medidor = texto(d.medidor, 12);
      if (!item || valor === null || !medidor) return { error: "DATOS_INVALIDOS" };
      return { rpc: "rpc_mantenimiento_lectura_registrar", params: { p_item_id: item, p_medidor: medidor,
        p_valor: valor, ...comunes } };
    }
    case "PREVENTIVO": {
      const item = uuid(d.item_id);
      const prev = uuid(d.preventivo_id);
      if (!item || !prev) return { error: "DATOS_INVALIDOS" };
      return { rpc: "rpc_mantenimiento_preventivo_ejecutar", params: { p_preventivo_id: prev, p_item_id: item,
        p_valor_medidor: numero(d.valor_medidor), p_taller: texto(d.taller, 200),
        p_observaciones: texto(d.observaciones), ...comunes } };
    }
    case "RECARGA": {
      const item = uuid(d.item_id);
      const ini = numero(d.presion_inicial);
      const fin = numero(d.presion_final);
      if (!item || ini === null || fin === null) return { error: "DATOS_INVALIDOS" };
      return { rpc: "rpc_era_recarga_registrar", params: { p_item_id: item, p_presion_inicial: ini,
        p_presion_final: fin, p_compresor: texto(d.compresor, 200), p_observaciones: texto(d.observaciones),
        ...comunes } };
    }
  }
  return { error: "ACCION_INVALIDA" };
}

// Pruebas de fs-movil/seguridad.ts (sin dependencias):
//   node supabase/functions/fs-movil/seguridad.test.ts
// (Node ≥ 22.18 / 23.6 ejecuta TypeScript directamente; en Deno: deno run seguridad.test.ts)
import assert from "node:assert/strict";
import {
  armarLlamada, cabecerasCors, codigoParaPanel, esHashPin, esPinDeFabrica, generarToken, normalizarCodigo, sha256Hex, verificarPin,
} from "./seguridad.ts";

let fallas = 0;
async function caso(nombre: string, fn: () => void | Promise<void>) {
  try {
    await fn();
    console.log(`ok   ${nombre}`);
  } catch (e) {
    fallas++;
    console.error(`FAIL ${nombre}\n     ${(e as Error).message}`);
  }
}

// Vectores generados con app/core/security.py (hashlib.pbkdf2_hmac, 100.000 iteraciones).
const HASH_4821 = "00112233445566778899aabbccddeeff$b1222e96e7429389e7e72ffd143e862331496ecd822f10cfec80199e4ad703ca";
const HASH_5903 = "b322192633a52d139c52c207af007ba7$7d209c1801e4d2bd6e5e7b6b8f602268594b0ab7f8037fc267d30f22c019a253";

await caso("verifica un hash generado por la app de escritorio", async () => {
  assert.equal(await verificarPin("4821", HASH_4821), true);
  assert.equal(await verificarPin("4822", HASH_4821), false);
  assert.equal(await verificarPin("5903", HASH_5903), true);
});

await caso("rechaza formatos inválidos y PIN legado en claro", async () => {
  assert.equal(esHashPin("5903"), false);
  assert.equal(esHashPin("zz$11"), false);
  assert.equal(await verificarPin("4821", "4821"), false);
  assert.equal(await verificarPin("48a1", HASH_4821), false);
  assert.equal(await verificarPin("4821", null), false);
});

await caso("PIN de fábrica", () => {
  assert.equal(esPinDeFabrica("5903"), true);
  assert.equal(esPinDeFabrica("59030"), false);
});

await caso("token y sha256", async () => {
  const t = generarToken();
  assert.match(t, /^[A-Za-z0-9_-]{43}$/);
  assert.notEqual(generarToken(), t);
  assert.equal(await sha256Hex("abc"), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
});

await caso("normaliza códigos sueltos y URLs de etiquetas", () => {
  assert.equal(normalizarCodigo(" a1-01 "), "A1-01");
  assert.equal(normalizarCodigo("https://cuartel.github.io/fire-station/movil/?c=A1-07"), "A1-07");
  assert.equal(normalizarCodigo("https://cuartel.github.io/fire-station/movil/?c=DEP"), "DEP");
  assert.equal(normalizarCodigo("HTTPS://X.IO/MOVIL/-C=A2"), "A2");
  assert.equal(normalizarCodigo(""), null);
});

await caso("CORS respeta la lista de orígenes", () => {
  assert.equal(cabecerasCors("https://a.io", ["*"])["Access-Control-Allow-Origin"], "*");
  assert.equal(cabecerasCors("https://a.io", ["https://a.io"])["Access-Control-Allow-Origin"], "https://a.io");
  assert.equal(cabecerasCors("https://malo.io", ["https://a.io"])["Access-Control-Allow-Origin"], undefined);
});

await caso("arma las llamadas a las RPC y rechaza datos mal formados", () => {
  const extra = { cliente_id: null, fecha_hora: null };
  const id = "3f2a8c4e-1b2d-4c5e-8f9a-0b1c2d3e4f5a";
  const r = armarLlamada("RECARGA", { item_id: id, presion_inicial: "300", presion_final: "2200,5" }, extra);
  assert.ok(!("error" in r));
  if (!("error" in r)) {
    assert.equal(r.rpc, "rpc_era_recarga_registrar");
    assert.equal(r.params.p_presion_final, 2200.5);
    assert.equal(r.params.p_origen, "MOVIL");
  }
  assert.deepEqual(armarLlamada("RECARGA", { item_id: "x", presion_inicial: 1, presion_final: 2 }, extra),
                   { error: "DATOS_INVALIDOS" });
  assert.deepEqual(armarLlamada("CONTROL", { ubicacion_id: id, items: [{ item_id: id }] }, extra),
                   { error: "DATOS_INVALIDOS" });
  assert.deepEqual(armarLlamada("BORRAR", {}, extra), { error: "ACCION_INVALIDA" });
  const c = armarLlamada("CHECKLIST", { item_id: id, frecuencia: "SEMANAL",
                                       respuestas: [{ tarea_id: id, estado: "OK" }] }, extra);
  assert.ok(!("error" in c) && c.rpc === "rpc_mantenimiento_registrar");
});

await caso("codigoParaPanel: etiquetas, cajones, URL y N° de serie", () => {
  assert.equal(codigoParaPanel("a1-s01"), "A1-S01");                                   // cajón
  assert.equal(codigoParaPanel("https://x.io/movil/?c=A1-S03"), "A1-S03");
  assert.equal(codigoParaPanel(" era-001 "), "ERA-001");
  assert.equal(codigoParaPanel("MSA 778/12"), "MSA77812");                            // serie tipeada
  assert.equal(codigoParaPanel("msa-778-12"), "MSA-778-12");                          // la base la compara sin guiones
  assert.equal(codigoParaPanel(""), null);
  assert.equal(codigoParaPanel("¡¡"), null);
});

if (fallas) {
  console.error(`\n${fallas} prueba(s) fallaron`);
  process.exit(1);
}
console.log("\nTodas las pruebas pasaron");

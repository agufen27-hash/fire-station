# Página móvil de Fire Station (QR)

`index.html` es una página estática: la guardia la abre desde el celular,
escanea el QR de un móvil, de un ítem o de un cilindro, y firma con legajo y PIN.

- **Móvil (A1):** checklists con semáforo, preventivos (lectura de odómetro u
  horas y registro del service) y control de inventario ítem por ítem
  (Presente / Falta / Dañado). El control **no modifica el inventario**: solo
  deja novedades para el Administrador.
- **Cilindro ERA:** registro de la recarga (presión inicial y final, con el %
  de carga calculado en vivo).

Los datos pasan por la Edge Function `fs-movil` (`supabase/functions/fs-movil`).
La página no guarda claves: el token de sesión dura 12 h y se vence a las 2 h
sin uso. Cada registro vuelve a pedir el PIN.

## Puesta en marcha (una sola vez)

1. **Base de datos:** aplicar las migraciones
   `20261203131607_*`, `20261203132057_*` y `20261203132148_*` (ya aplicadas en producción el 2026-12-03).
2. **Edge Function:** desplegar `fs-movil` con `verify_jwt = false` (ya está
   en `supabase/config.toml`):
   `supabase functions deploy fs-movil --no-verify-jwt`
3. **PIN en la nube:** en la PC, *Personal y Unidades → ☁️ Sincronizar a Cloud*.
   Así se sube el hash del PIN de cada bombero (nunca el PIN).
   - El PIN de fábrica (5903) no sirve en el celular: cada uno tiene que
     cambiarlo antes en la PC.
4. **Publicar la página:** cualquier hosting estático con HTTPS sirve (la
   cámara exige HTTPS). Hay que publicar **solo** la carpeta `web/movil`,
   no el repositorio entero. Opciones:
   - Netlify Drop o Cloudflare Pages, subiendo esta carpeta.
   - Un repositorio aparte, solo con `index.html`, con GitHub Pages activado.

   Ojo: GitHub Pages sobre este repositorio publicaría todo el código fuente.
5. **CORS:** en Supabase → Edge Functions → Secrets, definir
   `FS_MOVIL_ORIGENES=https://<dominio-de-la-página>`. Sin esto, la función
   acepta llamadas desde cualquier origen.
6. **Etiquetas:** en `data/config.json` de la PC agregar la sección de abajo.
   Desde ese momento las etiquetas QR impresas llevan la URL (`…/?c=A1-07`):
   la cámara común del celular abre el panel directo, y la pistola lectora de
   la PC sigue leyendo el código igual.

   ```json
   "movil": { "url_base": "https://<dominio-de-la-página>/" }
   ```

## Seguridad

- **Bloqueos de PIN:** 5 PIN errados por legajo o 20 por IP en 15 minutos
  bloquean el acceso un rato. Todos los intentos quedan registrados en
  `movil_intentos`.
- **Registros inmutables:** checklists, controles, lecturas, services y
  recargas no se pueden editar ni borrar. Cada uno guarda la hora del
  servidor, el legajo y el nombre de quien firmó, el método (`LEGAJO_PIN`),
  la IP, el dispositivo y una huella SHA-256 que se verifica con
  `fs_verificar_huella`.
- **Riesgo conocido:** un PIN de 4 dígitos protegido con PBKDF2 se puede
  adivinar por fuerza bruta si alguien obtiene el hash. Por eso la
  `service_role` key no tiene que salir de las PC del cuartel. Un PIN de 6 o
  más dígitos ayuda.

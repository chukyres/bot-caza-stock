# 📚 Bot caza-stock · Mushoku Tensei (novela ligera, Panini, español)

Revisa cada 45 minutos, gratis en GitHub Actions, si los tomos **9, 10, 12, 13, 14, 15, 16, 17 y 18**
de la novela ligera vuelven a tener stock, y te avisa por correo con el tomo, la tienda, el precio y el enlace.

## Estructura

```
bot-caza-stock/
├── monitor.py                  # el bot (configuración arriba del todo)
├── requirements.txt            # dependencias (requests, beautifulsoup4)
├── state.json                  # memoria anti-spam (la actualiza el bot)
├── .gitignore
└── .github/workflows/
    └── monitor.yml             # programación cada 45 min + commit de state.json
```

## Fuentes monitoreadas (verificadas en diciembre de 2026)

| Tienda | Plataforma real | Método |
|---|---|---|
| Bazar Historias | WooCommerce | API pública `/wp-json/wc/store/v1/products` |
| Dame Mi Manga | WooCommerce | API pública Store API |
| Akumetsu Manga Store | WooCommerce | API pública Store API |
| Tsuki Manga Store (ahora `www.tsukimanga.cl`) | Bsale | buscador + JSON de stock de la ficha |
| Panini México | Magento | GraphQL (vista `mexico`) + buscador + `/reimpresiones` + fichas `…-novela-nXX` |
| Buscalibre Chile | propia | buscador HTML (descarta ISBN en inglés) |

> **Ninguna de las 4 tiendas chilenas usa Shopify**, así que sus endpoints `suggest.json` no existen.
> El bot igualmente soporta Shopify: agrega la tienda a `SHOPIFY_STORES` en `monitor.py`.
> Para añadir otra tienda WooCommerce o Bsale, agrégala a `WOOCOMMERCE_STORES` o `BSALE_STORES`.

## Reglas de filtrado

- Debe ser Mushoku Tensei y decir **"novela"/"novels"** en el título. Si no lo dice, solo se acepta
  si aparece "novela", "novels" o "rifujin" en las etiquetas o la descripción **y** el precio supera el mínimo.
- Se descarta: precio **< $16.500 CLP** (manga), "manga", "comic", "fujikawa", Panini España,
  inglés (Seven Seas, Airship, "light novel" sin Panini), japonés (Kadokawa), francés, spin-offs, packs y colecciones.
- El número de tomo se extrae por regex con límites: "10" nunca se lee como "1", "19" nunca como "9", y "09" equivale a 9.
- `ACEPTAR_EDICION_ARGENTINA = True`: Dame Mi Manga y Tsuki venden la novela como "Panini Argentina"
  (lleva el ISBN mexicano 978-607). Ponlo en `False` si solo quieres la etiqueta México.
- Las **preventas** también se avisan, marcadas como "PREVENTA" (`ALERTAR_PREVENTAS`).
- **Anti-spam:** `state.json` guarda lo ya avisado. No se repite el aviso mientras siga en stock;
  si se agota y vuelve, se avisa de nuevo. Si una tienda falla, su registro se conserva (no hay falsos "volvió").

---

## 🚀 Guía paso a paso (desde cero)

### Paso 1 · Contraseña de aplicación de Gmail

1. Entra a <https://myaccount.google.com/security> y activa la **Verificación en 2 pasos** (es obligatoria).
2. Ve a <https://myaccount.google.com/apppasswords>.
3. En "Nombre de la app" escribe `bot-caza-stock` y pulsa **Crear**.
4. Copia la contraseña de 16 letras (por ejemplo `abcd efgh ijkl mnop`). Los espacios dan igual, el bot los quita.
   **Guárdala:** Google no vuelve a mostrarla.

### Paso 2 · Crear el repositorio en GitHub

1. Entra a <https://github.com/new>.
2. Nombre: `bot-caza-stock`. Visibilidad recomendada: **Public**.
   - En repos públicos los minutos de Actions son **ilimitados y gratis**. El código y `state.json` no contienen
     nada privado; tus credenciales van en *Secrets*, que nunca se ven.
   - En repos privados tienes 2.000 min/mes gratis. Con ~32 ejecuciones al día de ~1 minuto quedas muy cerca
     del límite; si lo eliges privado, considera cambiar el cron a cada hora.
3. **No** marques "Add a README" (ya tienes uno). Pulsa **Create repository**.

### Paso 3 · Subir los archivos

**Opción A: desde la terminal** (en la carpeta del proyecto):

```bash
git init
git add .
git commit -m "Bot caza-stock Mushoku Tensei"
git branch -M main
git remote add origin https://github.com/TU_USUARIO/bot-caza-stock.git
git push -u origin main
```

**Opción B: desde la web:** en el repo vacío pulsa *uploading an existing file* y arrastra todo el contenido
de la carpeta. La carpeta `.github` está oculta en Windows: actívala en el Explorador con *Vista → Mostrar → Elementos ocultos*.
Si no se sube, créala a mano con *Add file → Create new file* y el nombre `.github/workflows/monitor.yml`.

### Paso 4 · Configurar los Secrets

En el repo: **Settings → Secrets and variables → Actions → New repository secret**. Crea estos tres:

| Nombre | Valor |
|---|---|
| `EMAIL_USER` | tu Gmail completo, ej. `tucorreo@gmail.com` |
| `EMAIL_PASS` | la contraseña de aplicación del paso 1 |
| `EMAIL_TO` | dónde recibir las alertas (puede ser el mismo Gmail; varios separados por coma) |

### Paso 5 · Activar Actions y dar permiso de escritura

1. **Settings → Actions → General**:
   - *Actions permissions*: "Allow all actions and reusable workflows".
   - *Workflow permissions*: marca **"Read and write permissions"** y guarda (así el bot puede hacer commit de `state.json`).
2. Pestaña **Actions**: si aparece un botón para habilitar los workflows, púlsalo.

### Paso 6 · Probar

1. **Actions → Monitor stock Mushoku Tensei → Run workflow**, elige `test-email` y pulsa **Run workflow**.
   En 1–2 minutos debería llegarte "✅ Prueba del bot caza-stock". Mira también en Spam.
2. Ejecuta de nuevo con `normal`. Cuando se probó (5 de diciembre de 2026) había stock del
   **tomo 10 en Panini México** y del **tomo 12 en Akumetsu**, así que lo normal es que te llegue una alerta en la primera ejecución.
3. Desde ahí corre solo cada 45 minutos. Puedes ver cada ejecución y su resumen por tomo en la pestaña Actions.

### Probar en tu PC (opcional)

```bash
pip install -r requirements.txt
python monitor.py --dry-run -v          # revisa todo y explica cada descarte, sin enviar ni guardar
```

Para probar el correo en local (PowerShell):

```powershell
$env:EMAIL_USER="tucorreo@gmail.com"; $env:EMAIL_PASS="abcdefghijklmnop"; $env:EMAIL_TO="tucorreo@gmail.com"
python monitor.py --test-email
```

---

## Notas importantes

- **Retrasos de GitHub:** los `schedule` de Actions no son exactos y en horas de mucha carga pueden atrasarse entre 5 y 30 minutos.
- **Inactividad:** GitHub pausa los workflows programados de repos públicos tras **60 días sin actividad**.
  Si pasa, te avisará por correo; reactívalo en la pestaña Actions con *Enable workflow*.
- **Fallos:** si fallan *todas* las tiendas o falla el envío del correo, la ejecución queda en rojo y GitHub te avisa por email.
  Si falla una sola tienda, se registra como aviso y el resto sigue funcionando.
- **Cambios en las tiendas:** si una tienda cambia de plataforma, ejecuta `dry-run` y revisa el log.
  Las URL y los parámetros están todos en la sección de configuración de `monitor.py`.
- **Panini México** vende en pesos mexicanos; revisa si envía a tu país antes de comprar.
- El bot hace ~20 peticiones por ejecución con pausas aleatorias de 1–3 s y usa APIs públicas que las propias tiendas
  exponen. No intenta saltarse protecciones anti-bots: si una tienda bloquea, simplemente se omite en esa ejecución.

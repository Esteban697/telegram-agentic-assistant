# DOMIQ: lista de la compra compartida

Integración saliente con **DOMIQ** (`/api/v1/assistant/*`): el asistente es el canal de
Telegram y DOMIQ es la autoridad sobre la lista del hogar. El contrato vive en el repositorio de
DOMIQ (`integrations/TELEGRAM.md` y su `openapi.json`); este documento describe **este** lado.

```
Telegram ──► asistente (estado de conversación) ──HTTPS+HMAC──► DOMIQ ──► lista del hogar
```

## Qué hay implementado

| Pieza | Archivo |
|---|---|
| Cliente firmado (HMAC), envoltura `{data, meta}`, errores tipados | `app/integrations/domiq.py` |
| Taxonomía de errores (`domiq_unmapped`, `domiq_ambiguous`, …) | `app/errors.py` |
| Ajustes `DOMIQ_*` y validación de arranque | `app/config.py` |
| Herramientas `preview_grocery_command` (nivel 0) y `execute_grocery_intent` (nivel 1) | `app/tools/grocery.py` |
| Clave de idempotencia desde el `update_id` de Telegram | `app/logging_config.py::current_update_id` |
| Pruebas (vector de firma publicado, mapeo de errores, política) | `tests/unit/test_domiq_client.py`, `tests/unit/test_grocery_tools.py` |

## Flujo

1. El usuario escribe una frase normal, en español: `añade dos leches de avena y café`.
2. El modelo interpreta la frase y **construye él mismo el intent** (el contrato lo permite,
   §10) con las cantidades y unidades que el usuario dijo; después llama a
   `execute_grocery_intent` en el mismo turno. DOMIQ revalida todo y sigue siendo la autoridad.
3. Las altas se aplican al momento, sin turno de confirmación: es lo que pide la especificación
   del producto. El libro de herramientas registra la escritura.
4. Si la respuesta trae `needs_clarification` (un `409 AMBIGUOUS_ITEM`), el asistente pregunta
   cuál de los candidatos es. En el mensaje siguiente **no hay `item_id`**: los resultados de
   herramienta no sobreviven entre turnos, así que el modelo repite el comando con la unidad
   canónica pegada al nombre (`café pack`, no `café paquete`). DOMIQ resuelve así sin estado.
   Los candidatos llegan al modelo como datos; un fallo sólo le daría el código de error.
5. La respuesta se compone en español a partir de `action`, `items` y `counts`; el `message` de
   la API viene en inglés y no se reenvía tal cual.

**Por qué el modelo construye el intent y no `preview`:** el parser determinista de DOMIQ
entiende frases de comando en inglés (`add two oat milks and coffee`); con una frase en español
devuelve **un único artículo cuyo nombre es la frase entera**. Verificado contra la API local el
2026-12-20. `preview_grocery_command` sigue registrada pero es opcional y su descripción lo
advierte, para que el modelo no vuelva a caer en ella.

Sin tope de aprobación: la escritura es de nivel 1 (REVERSIBLE) y queda auditada. Cambiar el
nivel a `EXTERNAL` en `app/tools/grocery.py` añadiría el botón de aprobación.

## Configuración

```env
DOMIQ_ENABLED=false
DOMIQ_API_BASE_URL=http://127.0.0.1:8000   # fuera de development, https obligatorio
DOMIQ_SHARED_SECRET=                       # = TELEGRAM_SHARED_SECRET de DOMIQ
DOMIQ_TIMEOUT_SECONDS=15
```

`DOMIQ_SHARED_SECRET` es un secreto de despliegue: en producción va en Secret Manager y se monta
con `--set-secrets`; nunca se escribe en el repositorio ni se pasa por `argv`.

## Qué falta para producción

1. Una URL https del API de DOMIQ (no la PWA ni Vite). Hoy el valor por defecto es local.
2. El secreto compartido en Secret Manager en **los dos** lados, rotado a la vez.
3. Añadir `DOMIQ_*` a `scripts/deploy.sh` (variables + `--set-secrets`). No se hizo todavía
   porque el despliegue queda con la integración desactivada hasta que exista la URL.
4. Vincular el id numérico de Telegram de cada miembro en DOMIQ
   (`scripts/link_telegram.py --list` debe mostrar exactamente dos). El endpoint de vínculo es
   administrativo: el asistente no lo expone.
5. Dejar el webhook propio de DOMIQ apagado (`TELEGRAM_WEBHOOK_ENABLED=false`): solo un proceso
   debe recibir updates de Telegram.

## Límites conocidos

- **Aclaraciones en varios turnos**: sólo se pregunta y se espera la respuesta del usuario; no se
  guardan candidatos pendientes entre mensajes. La alternativa admitida por el contrato es pedir
  la unidad (`quita el café del paquete`). Guardar candidatos exige una tabla de estado, que es
  una decisión de esquema.
- **El modelo se equivoca al nombrar herramientas.** Con `gpt-oss:120b-cloud` se observaron
  `executes_grocery_intent` y hasta un `assistant<|channel|>commentary` (fugas de la plantilla de
  chat). El nodo de herramientas ahora le devuelve `unknown_tool` con la lista de nombres válidos
  en vez de tumbar el turno; aun así, un modelo más fiable reduce estos turnos perdidos.
- **Reloj**: la firma exige ±300 s respecto al reloj de DOMIQ. Cloud Run sincroniza por NTP.
- **Un solo consumidor de Telegram**: el asistente es el canal; el adaptador webhook de DOMIQ no
  se usa.

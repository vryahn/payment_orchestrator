# Batería de pruebas del orquestador

## Uso de la batería

Usa esta guía para revisar una versión del motor o repetir la auditoría después de un cambio en la demo, las reglas de reintento o los datos. Para una revisión integral, ejecuta el núcleo, recorre la demo publicada y registra el resultado de cada control. Para investigar un fallo puntual, selecciona los ID afectados y sus variantes. Anota qué comprobaste en cada interfaz o entorno. [Estándar compartido con Nutri](estandar-de-pruebas.md) · [Registro de resultados](#registro-de-resultados)

## 1. Reproducir el núcleo desde un commit

Trabaja desde la raíz del repositorio, en el commit que vas a evaluar. El entorno de referencia es Ubuntu con Bash, Git, Python 3.12 con `venv`, Node.js 24 y npm. La instalación de paquetes, Chromium y la consulta de avisos de seguridad requieren red. El núcleo usa datos sintéticos y funciona sin cuentas de pagos, tokens MCP de producción ni claves de modelos. El proceso de navegador arranca su propio servidor local.

El bloque reproduce los pasos de CI. Instala primero las dependencias de producción y ejecuta el control de publicación antes de añadir las de análisis. Escribe los entornos, el dataset y las tablas reconstruidas en un directorio temporal cuya ruta muestra al empezar. Conserva esa ruta si vas a verificar el despliegue en el apartado 3. [Flujo de CI](../.github/workflows/startup.yml) · [Control de publicación](../check_release.py)

```bash
bash <<'BASH'
set -euo pipefail
repo=$(git rev-parse --show-toplevel)
cd "$repo"
git diff --quiet HEAD -- . || { echo 'Usa un checkout sin cambios en los archivos versionados.' >&2; exit 1; }
audit=$(mktemp -d)
echo "Directorio de auditoría: $audit"
git rev-parse HEAD
python3.12 --version
node --version

python3.12 -m venv "$audit/runtime"
py="$audit/runtime/bin/python"
"$py" -m pip install --require-hashes -r requirements.txt
"$py" -m pip check
"$py" check_release.py

python3.12 -m venv "$audit/auditor"
"$audit/auditor/bin/python" -m pip install pip-audit==2.10.1
"$audit/auditor/bin/pip-audit" --disable-pip --no-deps -r requirements-dev.txt

"$py" -m pip install --require-hashes -r requirements-dev.txt
mkdir "$audit/data"
(
  cd "$audit/data"
  "$py" "$repo/synth_attempts.py"
  "$py" "$repo/build_routing_tables.py"
  cmp "$repo/routing_tables.json" routing_tables.json
  cmp "$repo/routing_meta.json" routing_meta.json
  "$py" "$repo/backtest.py" --json > backtest_summary.json
  cmp "$repo/backtest_summary.json" backtest_summary.json
  "$py" "$repo/tests_backtest.py"
)

node analytics/test_funnel.mjs
npm install --prefix "$audit/browser" --no-fund --no-audit playwright@1.65.2
"$audit/browser/node_modules/.bin/playwright" install --with-deps chromium
PYTHON="$py" NODE_PATH="$audit/browser/node_modules" node tests_ui.cjs
BASH
```

En GitHub, abre la ejecución de **Runtime checks** que corresponda al SHA. El flujo existente se dispara por push o pull request a `main`. Para repetirlo sin modificar el repositorio, abre una ejecución que permita **Re-run all jobs**, o usa el bloque local con el mismo commit. [Historial de ejecuciones](https://github.com/vryahn/payment_orchestrator/actions/workflows/startup.yml)

## 2. Interpretar los resultados del núcleo

| ID | Control | Criterio de aceptación |
| --- | --- | --- |
| PAG-01 | Pagos y reintentos | La acción tiene destino ejecutable solo para `route` o `retry`. Fraude detiene la cadena incluso con proveedores caídos. Una autorización de resultado incierto pasa a revisión sin destino ejecutable, también cuando se alcanza el máximo de intentos. [Reglas](../tests.py) · [Integración](../tests_ai.py) |
| LED-01 | Ledger | Repetir una intención con su clave conserva un único evento. Un cambio de intención produce conflicto. El publicador recupera un fallo durante el envío. [Ledger](../tests_ledger.py) |
| CON-01 | Conciliación sintética | Los casos sintéticos distinguen autorización, captura y asiento disponible, y conservan las discrepancias para revisión. [Conciliación](../test_reconcile.py) |
| SEG-01 | Acceso a MCP | MCP anónimo devuelve 401 y la sesión autenticada puede listar herramientas. [Arranque](../test_startup.py) |
| IA-01 | Normalización local | El evaluador local rechaza clases inválidas y reintentos inseguros, mide abstenciones y compara con la referencia versionada. [Evaluador](../evals/decline_eval.py) · [Referencia](../evals/baseline.json) |
| DEP-01 | Dependencias | El inventario de dependencias no tiene avisos conocidos en la consulta completada. Un timeout del servicio de avisos bloquea este control hasta que se pueda repetir. [Flujo de CI](../.github/workflows/startup.yml) |
| UI-01 | UI, REST y MCP | Los ocho escenarios producen la misma próxima acción en Chromium, REST y MCP autenticado en español e inglés. A 320 px el contenido cabe con la evidencia desplegada. Al invalidar el importe se retira la decisión anterior. [Prueba de navegador](../tests_ui.cjs) |
| DAT-01 | Precisión y procedencia | Las tablas, metadatos y resumen reconstruidos coinciden byte a byte con los del commit. El replay y el motor coinciden en 84.011 primeros intentos de TEST × tres preferencias de coste × dos estados de disponibilidad, para 504.066 comparaciones en el conjunto actual. El caso con todos los proveedores caídos mantiene los intentos sin ruta en el denominador. [Paridad](../tests_backtest.py) · [Resultados y hashes](../backtest_summary.json) |
| TEL-01 | Privacidad y embudo | El colector valida origen y valores, mantiene los agregados, aplica la ventana de retención y separa el tráfico de verificación del informe de visitas. [Pruebas](../analytics/test_funnel.mjs) · [Definiciones](../analytics/README.md) |

En el informe de datos, registra los días de TRAIN y TEST, los primeros intentos evaluados, los aprobados observados y la estimación para cada preferencia de coste. La demo puntúa con el límite inferior de Wilson aprendido en TRAIN. El cambio frente al histórico sintético se expresa en puntos porcentuales.

**DAT-02 · Efecto de la política en datos sintéticos.** Para estudiar este efecto, usa por separado las probabilidades de aprobación del generador para el destino elegido y para la mezcla histórica. Contrasta esa diferencia con la estimada ponderando los resultados observados por la inversa de la probabilidad de asignación. Reporta un intervalo por política. Una mejora en pagos reales requiere datos operativos. [Diseño del replay](../backtest.py) · [Generador](../synth_attempts.py)

## 3. Verificar la demo publicada

**API-01 · Contrato y versión.** Desde la raíz del mismo checkout, asigna a `AUDIT_DIR` la ruta impresa en el apartado 1 y ejecuta este bloque. Compara el catálogo, metadatos y backtest publicados contra el commit y envía las ocho transacciones sintéticas completas a las operaciones de decisión y simulación. La respuesta de referencia sale de los mismos endpoints en un servidor de prueba local. Estas operaciones calculan recomendaciones.

```bash
"${AUDIT_DIR:?Asigna la ruta del apartado 1}/runtime/bin/python" - <<'PY'
import json
from urllib.request import Request, urlopen

from fastapi.testclient import TestClient
from api.index import app

base = "https://orchestrator.vryahn.com"
def remote(path, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    request = Request(base + path, data=data, headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=20) as response:
        return json.load(response)

with TestClient(app) as local:
    def check_artifacts():
        for path in ("/api/meta", "/api/cases", "/api/backtest"):
            response = local.get(path)
            response.raise_for_status()
            assert remote(path) == response.json(), path

    check_artifacts()
    cases = local.get("/api/cases").json()
    assert len(cases) == 8
    for number, case in enumerate(cases, 1):
        for path in ("/api/decide", "/api/simulate"):
            expected = local.post(path, json=case)
            expected.raise_for_status()
            assert remote(path, case) == expected.json(), (number, path)
    check_artifacts()
    print("Catálogo, metadatos, backtest y 16 respuestas coinciden.")
PY
```

- **MCP-01 · Publicación y MCP.** Registra el despliegue de Vercel y su SHA si tienes acceso. Si los artefactos difieren, identifica primero la versión servida. Para verificar MCP en el dominio, comprueba el 401 sin credenciales. Con un token de prueba autorizado, inicializa la sesión y llama a `route_transaction` con las mismas ocho entradas, incluido historial y proveedores caídos. Compara `next_action` con REST. Registra por separado la cobertura local y la de producción. [Contrato MCP](../MCP.md) · [Ejemplo de comparación](../tests_ui.cjs)
- **ACC-01 · Experiencia y accesibilidad.** En la demo con `?pilot=1#route`, selecciona ES solo con teclado. Activa en orden los casos 1, 7 y 5. El foco permanece en el botón y Orca con Chromium debe anunciar «Siguiente acción», el destino B, el destino C o la revisión necesaria, respectivamente, con su motivo. Anota navegador, lector y voz. En el instrumento A/B prueba ambos órdenes, consentimiento, siete actividades y exportación local a 320, 390 y 1280 px. Compara el JSON descargado con el texto para copiar. Pasa axe en cada estado y registra por separado el anuncio oído, el foco y los hallazgos automáticos. [Demo para la prueba](https://orchestrator.vryahn.com/?pilot=1#route) · [Instrumento](../public/piloto/index.html)
- **UX-01 · Comprensión de la demo.** En ambos idiomas, comprueba que el caso de estudio y la demo explican la misma decisión. Quien la lea debe poder identificar qué hacer tras el rechazo, qué proveedor interviene y qué cambia en comisión y aprobación estimada. Contrasta cifras y acciones con el API. Si solo se hizo una inspección técnica, deja la comprensión por participantes como pendiente. La batería predeterminada se ejecuta sin reclutar personas. [Caso en español](https://vryahn.com/es/work/routing/) · [Caso en inglés](https://vryahn.com/work/routing/)
- **TEL-02 · Embudo en producción.** Si repites el recorrido entre el caso y la demo, prepara el navegador para añadir `?sample=verification` al **POST del colector** antes de abrir la primera página. Intercepta las salidas de contacto. Comprueba apertura, primer escenario y primera salida en orden, con respuesta 204. Repite con DNT, GPC y `pilot=1` por separado y verifica cero intentos de envío. Si tienes acceso a D1, coteja los incrementos en `verification` y su exclusión del informe ordinario. Sin denominador, la conversión se registra como `NULL`. [Eventos y consulta](../analytics/README.md)
- **OPS-01 · Latencia.** Para repetir la medición externa, usa el primer escenario, cronometra hasta recibir el cuerpo y comprueba el contenido. En una conexión persistente, registra la primera petición por operación por separado, luego 20 pares alternando el orden de `decide` y `simulate`. Reporta errores, mediana y p95 por operación (p95 por rango más próximo), hora, región del cliente y versión. Esta muestra describe ese recorrido. Distinguir arranque frío de caliente o evaluar un objetivo de servicio requiere instrumentación o un objetivo acordado.

## 4. Controles que requieren otro entorno

| ID | Cuándo | Cómo repetir y qué registrar |
| --- | --- | --- |
| OPS-02 | Cambio en imagen, almacenamiento o publicador | Construye la imagen del SHA y usa un volumen de prueba nuevo. Comprueba el UID 10001, registra una intención sintética y ejecuta el worker. Tras detenerlo, arráncalo en otro contenedor con el mismo volumen. Repite la misma intención y comprueba un único evento en el JSONL y una cola pendiente vacía. El ledger corre en este entorno local. [Comandos Docker y contrato](../README.md#durable-outbox) |
| CON-02 | Cambio en la integración de Stripe | El núcleo ya prueba los estados con respuestas sintéticas. Para comprobar el proveedor, sigue la receta en un sandbox autorizado, con referencia única y credencial de prueba. Ante una respuesta perdida, busca por la referencia original antes de cualquier reenvío. Verifica una autorización, una captura y el mismo asiento al releerlo. Conserva `bank_payout: unverified` hasta contar con un abono bancario conciliado. [Procedimiento de sandbox](stripe_reconciliation.md#sandbox-reproduction) |
| IA-02 | Cambio en el modelo externo de normalización | El modo local se cubre en cada batería. Para evaluar un proveedor externo, usa ejemplos sintéticos aprobados, habilitación explícita y credenciales de prueba. Registra modo, versión, cobertura, abstenciones y reintentos inseguros. [Evaluador](../evals/decline_eval.py) · [Opciones de MCP](../MCP.md) |

<a id="5-guardar-el-resultado"></a>

## Registro de resultados

Copia la [plantilla de ejecución y sus estados](estandar-de-pruebas.md#plantilla-de-ejecución) a tu informe. En la cabecera indica fecha UTC, responsable, SHA, build o despliegue si aplica y alcance elegido. Abre una fila por ID, interfaz y variante. Para UI-01 especifica escenario e idioma. Para ACC-01 registra por separado teclado, axe y anuncio audible del lector. Omite los tokens y guarda los datos de operaciones reales o respuestas de participantes en el expediente privado.

Los informes históricos conservan «Pasa» y «Falla». Para compararlos con una ejecución nueva, corresponden a «Aprobado» y «Fallido». Un antiguo «Pendiente» puede indicar falta de acceso o de ejecución. Consulta el motivo registrado antes de clasificarlo.

Si cambia la política, las dependencias o el conjunto sintético, revisa la prueba y su criterio en el mismo cambio. Conserva el resultado anterior y explica por qué cambió la referencia antes de actualizarla.

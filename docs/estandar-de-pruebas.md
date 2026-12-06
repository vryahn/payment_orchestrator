# Estándar de documentación de pruebas

Nutri y el orquestador usan esta referencia para documentar sus baterías y comparar resultados. El catálogo, los comandos y los criterios de aceptación viven en la guía de cada producto. [Batería de Nutri](https://github.com/vryahn/nutri/blob/main/docs/REVISION-INTEGRAL.md#uso-de-la-batería) · [Batería del orquestador](bateria-de-pruebas.md#uso-de-la-batería)

## Qué contiene cada batería

- **Punto de entrada.** El README enlaza al apartado «Uso de la batería». Allí se indica cómo empezar una revisión integral o elegir los casos de una revisión focalizada.
- **Catálogo de casos.** Cada caso tiene un ID estable dentro de su proyecto, un resultado esperado y una forma de reproducirlo. Identifica los datos de prueba, el entorno y las variantes que cambian lo que se puede comprobar. Enlaza los comandos o el procedimiento manual que ya mantiene el equipo.
- **Registro de resultados.** Una observación corresponde a un caso, un cliente o interfaz y una variante en un entorno identificable. Conserva por separado la evidencia del simulador y del dispositivo físico, o la de una respuesta simulada y la de un proveedor en sandbox. Cada batería conserva sus propios criterios de cierre.

## Estados por variante

| Estado | Cuándo usarlo |
| --- | --- |
| Aprobado | Se ejecutaron los pasos y la evidencia demuestra el resultado esperado en esa variante. |
| Parcial | Se verificó una parte del recorrido. Indica hasta dónde llegó la comprobación y qué falta. |
| Fallido | Se reprodujo una diferencia entre el resultado esperado y el observado. Guarda los pasos y la evidencia. |
| Bloqueado | Una dependencia concreta impide ejecutar o completar la comprobación. Anota cuál es y cómo resolverla. |
| Pendiente | La variante está dentro del alcance y aún queda por ejecutar. |
| No aplica | La variante carece de sentido para ese cliente o entorno. Documenta la razón. |

Un recorrido de CI en verde acredita los casos que ejecutó. Si un caso pasa en REST y falla en la UI, registra ambos resultados. Si la revisión es focalizada, declara los ID y las superficies elegidas antes de interpretar la cobertura.

## Plantilla de ejecución

Registra una vez por ejecución la **fecha UTC**, el **responsable**, el **commit SHA** (y build o despliegue si aplica) y el **alcance**. En una revisión integral utiliza el catálogo completo. En una focalizada enumera los ID y las variantes elegidas. Para cada resultado usa esta fila, o los campos equivalentes de la matriz del proyecto.

| ID | Cliente o interfaz y variante | Entorno y versiones | Datos y pasos o enlace al caso | Esperado | Observado | Estado | Evidencia | Responsable y próxima comprobación si sigue abierto |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| … | … | … | … | … | … | Pendiente | … | … |

Vincula la evidencia con el SHA examinado. Un enlace al paso de CI, una respuesta sintética o un extracto redactado pueden bastar. Guarda fuera del repositorio público las credenciales, los datos personales y los identificadores de operaciones reales. Conserva el resultado inicial de un fallo y añade el de la repetición con su versión.

## Mantenimiento

Si cambia un comando, un recorrido o su resultado esperado, actualiza la entrada del producto en el mismo cambio y conserva el ID mientras represente el mismo caso. Si se retira, conserva su referencia en los informes históricos y evita reutilizarla para otra prueba. Si cambia el significado de un estado o un campo compartido, edita esta referencia y comprueba ambas guías, sus enlaces desde los README y la compatibilidad con sus matrices antes de cerrar el cambio.

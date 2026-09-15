# Contribuciones

## Requisitos previos

- Go 1.26.6, la versión utilizada por CI.
- Node.js 24 o superior con Corepack habilitado.
- `just` 1.57 o superior.
- `curl`, `tar` y una herramienta SHA-256 para instalar la versión fijada de
  ShellCheck.
- Docker para las pruebas de integración con PostgreSQL.
- `kubectl` solamente para pruebas de aceptación en un clúster real.

La primera ejecución descarga los módulos Go y los binarios de Kubernetes
`envtest`. Instalá las dependencias de Console con
`corepack pnpm install --frozen-lockfile`. Usá `just --list` para descubrir los
comandos mantenidos.

## Código generado

Editá las fuentes autoritativas y ejecutá `just generate`; no edites directamente
los archivos generados:

- `contracts/molejo/clusteragent/v1alpha1/agent.proto` genera el contrato Go y
  gRPC del Agent.
- `contracts/openapi/control-plane-v1.yaml` genera los tipos del servidor Go del
  Control Plane y los tipos TypeScript de Console.
- `packages/kubernetes-api/apis/` genera el código de deep copy y `deploy/crds/`.
- Las migraciones y consultas del Control Plane generan
  `services/control-plane-api/internal/store/sqlc/`.

Inspeccioná siempre el diff generado antes de realizar el commit.

## Pruebas

Ejecutá la suite rápida sin servicios externos:

```bash
just test
```

Las pruebas de integración con PostgreSQL requieren Docker en ejecución.
Testcontainers inicia PostgreSQL 17.6 en un puerto aleatorio del host y lo
elimina después de la suite de cada paquete:

```bash
just integration-test
```

Para usar una instancia PostgreSQL existente en lugar de Docker, proporcioná
su URL:

```bash
MOLEJO_TEST_DATABASE_URL='postgres://user:password@host/database?sslmode=disable' just integration-test
```

`just verify` ejecuta ambas suites y todos los controles de calidad del
repositorio.
`just ci` también verifica que la generación y el formato no modifiquen el
worktree.

`just lint` ejecuta la misma configuración de `golangci-lint` sobre los dos
módulos Go: el módulo del producto en la raíz del repositorio y el módulo
separado en `tools`. El baseline obligatorio prioriza la corrección y el ciclo
de vida de recursos. También exige causas encadenadas en `fmt.Errorf` y rechaza
asignaciones muertas, copias obsoletas de variables de bucle, nombres inválidos
de errores y salidas que omiten limpiezas con `defer`. Los comentarios de
paquete, la capitalización de mensajes de error, las APIs obsoletas y las
reescrituras `QF` siguen excluidos donde el baseline actual todavía tiene muchos
hallazgos históricos. `just script-check` verifica la sintaxis Bash y ejecuta la
versión de ShellCheck fijada por el repositorio y validada por checksum. La
primera ejecución la descarga en `MOLEJO_TOOL_CACHE` o en un caché temporal
privado.

Usá `just quality-report` para inspeccionar la complejidad ciclomática, el
tamaño de las funciones y las advertencias de mantenibilidad en código Go que
no sea de prueba. Este informe es diagnóstico durante el baseline alfa y no
falla por los hallazgos. Sus límites actuales son complejidad superior a 20,
más de 120 líneas o 70 instrucciones por función e índice de mantenibilidad
inferior a 20. No hay un control bruto del tamaño de archivo; revisá las
funciones informadas según su cohesión y responsabilidad.

Durante el desarrollo, usá primero el comando del menor alcance relevante:

```bash
just operator-test
just cluster-agent-test
just control-plane-test
just contract-test
just distribution-test
```

Console también puede verificarse de forma independiente:

```bash
just frontend-check
just frontend-test
just frontend-build
```

El control de lint de Console rechaza aserciones non-null inseguras, dependencias
incompletas de hooks y callbacks iterables que devuelven valores por accidente.
El control Ruff de los laboratorios amplía las verificaciones básicas con
Bugbear, orden de imports, simplificaciones seguras, actualizaciones de Python y
diagnósticos propios de Ruff.

## Estrategia de pruebas

- Platform Operator: pruebas puras de renderizado, después `envtest`, usando Kind
  solamente cuando el comportamiento requiera un clúster real.
- Cluster Agent: decisiones basadas en tablas, TLS real con gRPC en memoria y
  clientes Kubernetes simulados solamente para efectos exactos de persistencia.
- Control Plane: pruebas puras de dominio e integraciones controladas; usá
  PostgreSQL real para transacciones, restricciones, migraciones, concurrencia e
  idempotencia.
- Console: controles estáticos y pruebas de integración con Vitest y Testing
  Library; usá Playwright solamente cuando el comportamiento dependa del navegador
  o de la integración completa entre frontend y backend.

Preferí resultados observables y aserciones que esperen el estado final antes que
detalles de implementación y esperas de duración fija. Agregá pruebas end-to-end
amplias solamente cuando el comportamiento no pueda probarse en una capa inferior.
Nunca incluyas credenciales, claves privadas, certificados o kubeconfigs en
snapshots.

La prueba integral mantenida usa el runner de conformidad versionado:

```bash
just molejo-conformance kind
```

Crea y elimina un Kind y un registry aislados, instala los mismos charts de
`molejoctl` y ejecuta `alpha-core/v1` y `http-publication/v1`. La publicación
despliega el dominio exacto, agrega una dirección del pool en el mismo puerto,
retira la dirección exacta preservando el pool y finalmente retira la aplicación,
con Gateway y TLS local reales. El directorio privado impreso conserva JSON y
JUnit de los perfiles y del harness; los artefactos de build y credenciales
permanecen en el scratch eliminado. Requiere Docker, Helm, OpenSSL, jq y kubectl
y nunca usa el contexto actual del clúster.

Los targets persistentes requieren un Workspace de prueba existente. La gestión
del binding se admite solamente en targets descartables. `run` registra la
identidad del target antes de los efectos y `cleanup --run-dir <directorio>`
retoma la limpieza desde el ledger privado. En un target persistente, el hostname
Exact efímero puede usar un listener wildcard indicado mediante
`--publication-exact-listener-hostname`.

El workflow dedicado se ejecuta una vez por push, disparo manual y día UTC.
Durante la calibración alfa permanece no bloqueante; debe volverse obligatorio
para las rutas cubiertas solamente después de diez ejecuciones calificadas
exitosas en días distintos.

## Pruebas de aceptación en K3s

Estas pruebas para mantenedores no forman parte de `just verify` porque
requieren un clúster existente:

```bash
tools/testing/control-plane-k3s.sh verify --context molejo-k3s
tools/testing/tls-k3s.sh verify --context molejo-k3s --file ./tls-setup.yaml
```

Los modos `teardown` y `cycle` del script del Control Plane modifican el clúster
y requieren el argumento explícito `--confirm <context>`. La verificación TLS es
de solo lectura. Ejecutá los scripts sin argumentos para ver su uso completo.

La aceptación del borde público también es de solo lectura y permanece separada
de los perfiles de aplicación:

```bash
tools/testing/public-edge-acceptance.sh --output ./public-edge-evidence
```

Verifica `molejo.dev`, `cloud.molejo.dev`, el HTTP 401 con desafío Bearer del
Registry y la vigencia mínima de los certificados. Marcadores opcionales de
cuerpo confirman la identidad del apex y de la Consola; la evidencia conserva
solamente el hash SHA-256 del contenido. No modifica DNS, Gateway, rutas ni TLS.

## Commits

- Usá mensajes Conventional Commits en inglés.
- Agregá un cuerpo al commit cuando el cambio incluya más de tres archivos.
- Agregá al stage solamente los archivos que pertenezcan al cambio.

## Herramientas de laboratorio de infraestructura

Para infraestructura de pruebas en Python, OpenTofu y Ansible, seguí la
[guía de desarrollo de los labs](../../tools/testing/labs/README.md). Prepará Python 3.12.14
con uv 0.11.26 y `uv sync --locked`, como indica la guía, y ejecutá `just lab-check` y `just script-check`. El CI
ejecuta el gate local sin credenciales cloud; los ciclos reales requieren entradas
AWS explícitas y una eliminación verificada. Estas stacks pertenecen a Molejo, no a Foundation.

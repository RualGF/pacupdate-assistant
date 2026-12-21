# pacupdate-assistant

Asistente de actualizaciones inteligente para CachyOS/Arch: resume `checkupdates`,
distingue cambios reales de rebuilds, clasifica paquetes conocidos y busca
changelogs automáticamente en GitHub/GitLab.

## Setup

    python3 -m venv .venv
    source .venv/bin/activate
    pip install -r requirements.txt

Crea un archivo `.env` en la raíz con tu token de GitHub (classic, sin scopes,
solo para subir el límite de la API pública a 5000/hora):

    GITHUB_TOKEN=ghp_...

## Uso

    python3 main.py

Si alguna fuente falla, el informe indica cuál y muestra las actualizaciones
confirmadas de las demás. En ese caso el comando termina con código `1`.

El informe compara las actualizaciones pendientes con la última consulta completa.
Si hay novedades, cuenta las nuevas, las modificadas y las que siguen igual.
Cuando cambia la versión disponible de hasta tres paquetes, muestra cada uno
con su versión anterior y la actual, aunque haya muchas actualizaciones nuevas.
También detalla las nuevas si entre nuevas y modificadas suman tres o menos.

Al buscar notas, el informe distingue una fuente sin identificar, una versión
localizada sin notas y una consulta incompleta. Las consultas de repositorios
que fallan se pueden volver a intentar en la siguiente ejecución.

Las notas verificadas se guardan durante 24 horas en `cache/release_notes.sqlite3`.
Si la fuente, sus ajustes o las versiones del salto cambian, se consulta de nuevo.
Cada ejecución comprueba las actualizaciones pendientes.

El informe muestra el texto de notas de hasta 550 caracteres. Para notas más
largas muestra el enlace a la fuente. Si faltara el enlace, muestra un extracto.

Los paquetes que se actualizan juntos aparecen en la categoría del paquete
principal. Por ejemplo, `foot` y `foot-terminfo` comparten una entrada en
Terminales y shells. Si la base no está clasificada, se usa la categoría común
de los miembros clasificados, la de la familia o, en último lugar, Sistema.
El contador incluye todos los paquetes, incluso cuando comparten una entrada.

El resumen de rebuilds agrupa cinco o más paquetes de la misma base o grupo
de pacman cuando coinciden la versión y los dos valores de `pkgrel`.

### Fuentes automáticas

La fuente de `data/packages.yaml` tiene prioridad. Si el paquete requiere
notas y no tiene una fuente configurada, el asistente comprueba estos datos
en orden.

1. Repositorio de GitHub o GitLab.com declarado en la web de pacman.
2. Metadatos de la distribución Python instalada por ese paquete. Para
   localizar la distribución se consulta `pacman -Ql`, incluso si ejecutas el
   asistente desde un entorno virtual. Si falta el repositorio, se consulta
   la versión exacta en PyPI con el nombre de la distribución.
3. Web o primera descarga de la receta `PKGBUILD`. Se lee como texto. Para
   aceptar un candidato de GitHub se comprueban tanto el nombre del proyecto
   como una etiqueta correspondiente a la versión instalada.

Si pacman y Python apuntan a proyectos distintos tras comprobar las
redirecciones, o si el repositorio está archivado, se muestra un aviso.
El asistente conserva durante 90 días las asociaciones comprobadas.
Las entradas antiguas sin fecha se revisan cuando llega una actualización.
Un cambio en la base, la web o los metadatos de Python adelanta esa revisión.
Las referencias de PyPI y las búsquedas sin resultado se revisan también
al cambiar la versión de destino. Los fallos de red se vuelven a intentar
en la próxima ejecución.

Puedes revisar las fuentes sin actualizar paquetes ni modificar las cachés.

    python3 audit_sources.py
    python3 audit_sources.py python-numpy python-shtab python-pydantic-core

Sin argumentos se revisan los paquetes instalados con búsqueda automática
individual en las categorías que muestran notas. Con nombres explícitos
también puedes revisar paquetes de Sistema. La auditoría consulta las
fuentes de nuevo para la versión instalada e informa de discrepancias,
traslados, repositorios archivados y fuentes sin confirmar. Un aviso sobre
la fuente no determina si una versión concreta tiene notas.

El informe separa los cambios automáticos de los casos que requieren revisión,
las publicaciones sin repositorio y las consultas incompletas. Si aparece
un cambio automático, la flecha va del repositorio anterior al detectado.
El texto entre paréntesis indica de dónde procede la nueva información.
La auditoría deja intacta la caché. El programa la renovará cuando necesite
consultar las notas de una actualización.

Para configurar un historial general en `data/packages.yaml`, usa
`source: "changelog:https://…"`. Puedes añadir `release_notes` con
`format: release-links` para buscar un enlace por su título en el índice
(como en ReportLab), o `format: version-heading` para comprobar el encabezado
de un archivo (como en GRUB). En ambos casos, `title` debe incluir
`{version}`. Si no se confirma la versión, se conserva el historial general.

### Familias de paquetes

En `data/packages.yaml` puedes clasificar una familia completa sin enumerar
sus componentes. Por ejemplo, esta entrada cubre también `bpf`, `cpupower` y
`hyperv` cuando se actualizan por separado.

```yaml
tools:
  linux-tools:
    group: true
    description: "Herramientas del kernel Linux"
```

La categoría individual tiene prioridad. Si falta, se busca la del paquete
base (`pkgbase`), por ejemplo `foot` para `foot-terminfo`. Después se comprueban
los grupos de pacman del paquete y de su base. Solo se usan grupos marcados
con `group: true`, para evitar agrupar programas por pertenecer a colecciones
generales como `cachyos`. Esta marca también permite agrupar una familia que
comparte nombre con un paquete, como LLVM, sin separar sus rebuilds.

Los componentes que heredan categoría conservan su propia descripción de
pacman si aparecen solos. Para compartir notas de forma explícita se usa
`source: "shared:..."`. Los nombres visibles se editan en `data/aliases.yaml`.

Las variantes `lib32-` se agrupan con su versión nativa cuando ambas están
pendientes en la misma categoría y coinciden las versiones de origen y destino.
El asistente comprueba que las dos bases tengan la misma web en pacman o el
mismo repositorio configurado, o que se haya declarado el vínculo con `shared:`.
Si solo llega una variante, verás su nombre y su versión. Los cambios exclusivos
de `pkgrel` se tratan por separado.

En KDE Gear, Plasma, KDE Frameworks y Qt 6 se buscan los apartados de cada
componente en la página de la versión. En los grupos, los nombres de los
apartados verificados se pueden pulsar en terminales compatibles con enlaces
OSC 8. La URL general sigue visible para poder copiarla.

## Configuración

- `data/packages.yaml` agrupa los paquetes por uso. `development` reúne lenguajes
  como Python y PHP, editores y herramientas de desarrollo. `terminals` incluye
  emuladores y shells, y `desktop` agrupa Plasma, KWin y Wayland. También puedes
  usar `applications`, `gaming`, `tools`, `drivers`, `libraries` y `system`.
  El campo opcional `source` indica de dónde sacar el changelog.
  Los paquetes de `system`, incluidos los que están por clasificar, muestran
  su descripción de pacman. Para ver sus notas, asígnalos a otra categoría.
  Los paquetes `python-*` de `development` muestran la descripción de pacman
  antes de las notas de versión.
  - `github:owner/repo`
  - `gitlab:owner/repo`
  - En GitHub se consulta primero la publicación exacta. Los saltos entre
    parches consecutivos muestran esas notas directamente. Si falla el listado
    al buscar versiones intermedias, se conservan las notas exactas localizadas.
  - Si la publicación de GitHub o GitLab carece de notas, se buscan archivos
    AppStream, `CHANGELOG` y `NEWS` en la etiqueta de la versión. Para indicar
    un archivo concreto del repositorio, usa `release_notes.file`.
    En GitHub, `release_notes.prefer: file` da prioridad a la sección de la
    versión en ese archivo. La ruta admite `{version_major}`.
  - En saltos de versiones numéricas se muestran las notas intermedias que se
    puedan identificar en las publicaciones consultadas o en bloques del archivo.
    Un archivo sin una entrada identificable se muestra como changelog general.
    Los enlaces fijos se muestran como fuentes generales.
  - `mozilla` (solo firefox/thunderbird, plantilla de URL propia)
  - `link:https://...` (enlace fijo, para proyectos sin API de releases)
  - `cachyos-kernel:nombre-del-pkgbase` verifica en `.SRCINFO` la etiqueta del
    código fuente del kernel y consulta sus notas publicadas, incluso si solo
    cambia el `pkgrel`.
  - `shared:nombre-del-paquete` para paquetes que siguen la versión y las notas
    de otro, como los idiomas de Firefox. Si ambos parten de la misma versión y
    llegan a la misma, el paquete vinculado aparece debajo del principal y se
    muestran las notas una vez. Si el idioma se actualiza solo, conserva su
    propia entrada y consulta la referencia de la aplicación para esa versión.
  - Se detectan las actualizaciones de las aplicaciones, runtimes y extensiones
    Flatpak instalados. Las notas se buscan por versión exacta en AppStream.
    Un runtime o extensión que cambia de compilación dentro de la misma rama
    aparece como tal, con un aviso si faltan notas verificadas.
    Usa `flatpak:ID.de.LaAplicacion` para asignar un nombre y una categoría en este
    archivo. Si la versión es la misma, se muestra como actualización del paquete.
  - Para aplicaciones cuya web publica notas en tablas por plataforma, puedes
    añadir `release_notes` con `format: release-tables`, `url` y `platform`.
    Zoom usa esta fuente cuando AppStream no aporta notas para esa compilación.
  - Para índices de enlaces como el de Dropbox, usa `format: release-links`,
    `url` y `title: "Stable Build {version}"` en `release_notes`. Se busca el
    título completo de la versión entre los enlaces del mismo sitio.
- `data/aliases.yaml` — nombre bonito para mostrar en pantalla
- `cache/` — no tocar a mano; memoria de paquetes vistos y repos descubiertos

## Comprobaciones de desarrollo

Desde la raíz del proyecto y con el entorno virtual activo, ejecuta las pruebas
y revisa el código con Ruff. Las reglas de estilo y complejidad están en
`ruff.toml`. Ruff es una herramienta opcional de desarrollo.

    python3 -m unittest discover -s tests
    ruff check .
    ruff format --check .

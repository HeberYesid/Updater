# Parte Semanal

Un informe de actualizaciones para tu equipo Windows. Lee las notas de cada versión y elige qué instalar. La revisión semanal guarda el informe y termina; la ventana solo se abre cuando la necesitas.

## Primer uso

1. Haz doble clic en **Abrir informe.cmd**. También puedes abrir **Parte Semanal.pyw** con Python o ejecutar `python app.py` desde esta carpeta.
2. Inicia la primera revisión desde el informe. Abrir la ventana por sí solo no descarga ni instala actualizaciones.
3. Lee los cambios. Si el editor no los publica o la fuente no se pudo consultar, el informe lo indica. Puedes instalar un elemento o todos los que admitan instalación.
4. Marca **Tarea semanal** para revisar los lunes a las **10:00**, hora local. Windows puede recuperar una ejecución omitida cuando vuelvas a iniciar sesión. El aviso abre el informe guardado al pulsarlo. Conserva la carpeta de la aplicación en su ubicación mientras la tarea esté activa. Para moverla, desactiva la programación y actívala de nuevo desde la nueva carpeta.

Para explorar los botones **sin consultar la red ni cambiar el equipo**:

```powershell
python app.py --demo
```

Requiere Windows y Python 3.13 con Tk (incluido en la instalación estándar de python.org). La aplicación usa la biblioteca estándar, sin servidor, base de datos externa ni paquetes de Python que instalar. Los gestores consultados sí necesitan estar instalados y tener acceso a sus fuentes. Durante una revisión o instalación, los gestores pueden consumir más recursos que la aplicación.

**Apariencia.** Puedes seguir el tema de Windows o elegir claro u oscuro. La preferencia se guarda en `%LOCALAPPDATA%\ParteSemanal\tema.json`. En la demostración solo se conserva mientras la ventana esté abierta.

**Espera de seguridad.** Una versión solo se recomienda cuando han transcurrido **más de 24 horas** desde la publicación verificable de esa versión exacta. Si se publicó ayer a las 18:00, hoy a las 18:00 todavía está en espera. Si falta la fecha, no tiene zona horaria fiable o está en el futuro, no se recomienda ni se instala. El aviso semanal y «Actualizar todas» excluyen esas versiones. Los informes guardados antes de esta regla necesitan una nueva revisión para obtener las fechas disponibles. La fecha del escaneo o de un commit local no sustituye a la de publicación. La espera se aplica a la versión seleccionada, no certifica su contenido ni la antigüedad de las dependencias que pueda resolver el gestor.

## Datos locales

**Gestores.** La revisión consulta WinGet, Scoop, Chocolatey, npm, pnpm, Bun, uv y las extensiones de GitHub CLI que estén disponibles. Quedan fuera Copilot, las extensiones de VS Code, Cargo y Go. Para WinGet se consulta el manifiesto de la versión; para extensiones de GitHub CLI y paquetes globales se usan notas de la etiqueta exacta o el changelog cuando se puede verificar la procedencia. Chocolatey y Scoop pueden aportar un enlace en lugar del texto. Scoop depende de que su catálogo local esté actualizado. Si varios gestores reclaman un programa o no se puede actualizar un paquete de pnpm de forma aislada, la instalación automática queda bloqueada.

**Portables.** Pulsa **Editar fuentes portables** para abrir `portables.json`. Añade solo ejecutables que ya tengas y el repositorio oficial que publica sus versiones en GitHub. Por ejemplo (sustituye estos datos por los reales):

```json
[
  {
    "id": "herramienta",
    "name": "Mi herramienta portable",
    "path": "C:\\Herramientas\\Herramienta.exe",
    "repo": "proveedor/repositorio-oficial",
    "asset": "Herramienta-x64.exe",
    "version": "1.2.3"
  }
]
```

`asset` puede omitirse cuando el archivo publicado tiene el mismo nombre que el local. `version` solo sirve de referencia si el ejecutable no indica su versión. La instalación automática exige poder comprobar versión, arquitectura y SHA-256 del `.exe`; un ZIP, un instalador o una descarga sin esa información queda para revisión manual.

**MCP.** Los servidores locales de Claude Code, Codex y OpenCode se identifican leyendo su configuración, sin iniciarlos. Cuando se reconoce un paquete ya detectado por un gestor se anota su uso en ese mismo elemento. Un servidor con una versión fijada en el archivo de configuración es informativo; la app no reescribe ese archivo. Un servidor remoto no se instala en tu PC.

**Skills.** Se comparan repositorios Git reconocidos y las huellas de contenido registradas por `skills` (lock global v3 o de proyecto v2). Los orígenes públicos reconocidos son `anthropics/skills`, `openai/skills`, `vercel-labs/agent-skills` y `vercel-labs/skills`. La actualización automática de una copia Git exige que esté limpia y que se pueda avanzar hasta la revisión oficial sin sobrescribir cambios; las copias asociadas a un lock se actualizan manualmente. La app no recorre todo el disco buscando proyectos.

El informe se guarda en `%LOCALAPPDATA%\ParteSemanal\informe.json`. Incluye versiones, cambios disponibles y avisos de las fuentes que no se pudieron comprobar. Abrir de nuevo la ventana muestra esa copia; mira la fecha antes de instalar. Cuando una fuente falla, una lista vacía **no significa** que esa fuente esté al día. Si Windows no muestra el aviso, el informe sigue disponible desde el lanzador. Activar la programación crea una tarea del usuario, un acceso directo en Inicio y un protocolo local para abrir el aviso; desactivarla retira esos tres registros.

Una revisión programada nunca instala software. La instalación manual delega el trabajo en el gestor u origen de cada elemento. El resultado de cada elemento es independiente: si uno falla, las instalaciones anteriores no se deshacen. Para volver a una versión anterior, usa el procedimiento del programa o de su gestor.

Para retirar la utilidad, desactiva primero la programación semanal. Cierra la ventana y elimina la carpeta del proyecto; si también quieres borrar el historial local y tus registros de portables, elimina `%LOCALAPPDATA%\ParteSemanal`.

## Verificación de desarrollo

Para skills gestionadas por skills.sh se consulta también `skills check -g` y, si la carpeta de trabajo tiene `skills-lock.json`, `skills check -p`. Se reutiliza una copia instalada o en la caché de npm, sin descargar el CLI ni ejecutar `skills update`. Un aviso del CLI sin fecha verificable queda en espera. Las carpetas copiadas a mano que skills.sh no registra siguen requiriendo revisión manual.

```powershell
python -B -m unittest discover -s tests -v
```

Las pruebas usan datos de muestra y sustituyen las operaciones de instalación y registro de tareas. La demostración también usa un controlador aislado en memoria.

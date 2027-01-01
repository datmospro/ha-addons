# Panel de modelos

Proxy con ingress de Home Assistant hacia el Panel de modelos que corre en el PC
(GPU, Basalt, Glimmer). El acceso queda tras el login de HA y solo para
administradores (`panel_admin`). El puerto del add-on no se publica fuera.

El proxy añade la cabecera `X-Panel-Token` con el token de las opciones; el
backend del PC debe exigirlo en todas las rutas y el firewall de Windows solo
debe aceptar el puerto del panel desde la IP de Home Assistant.

Opciones: `pc_host` (IP LAN del PC), `pc_port` (8765) y `token` (secreto
compartido con el backend del PC).

## Recuperación en Windows

El motor se recupera en el PC mediante el Programador de tareas de Windows.
Home Assistant sigue accediendo al panel por ingress con el token habitual.

1. Copia `vigilar-motor-windows.ps1` a la carpeta del motor, junto a
   `Arrancar motor del panel.cmd` y la carpeta `logs`.
2. En el Programador de tareas, crea una tarea para el usuario que ejecuta el
   panel. Configúrala para que se repita cada minuto, indefinidamente, y para
   que ignore las ejecuciones nuevas mientras exista una en curso.
3. Usa `powershell.exe` como programa y estos argumentos, adaptando la ruta:
   `-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "F:\Panel Modelos\vigilar-motor-windows.ps1"`.

La tarea consulta `/api/session` en `127.0.0.1:8765`. Si el puerto queda libre,
usa el lanzador local para recuperar el motor. Si el puerto sigue ocupado y
la API falla, registra el incidente en `logs/panel-monitor.log`. Si la tarea se
configura para ejecutarse solo con la sesión iniciada, requiere una sesión de
Windows abierta para recuperar el motor.

## Recuperación del último modelo

Con `restore_last_model` activado, el add-on comprueba el panel cada 10 segundos
incluso sin una pestaña abierta. Guarda en `/data` el último modelo observado
como cargado y solicita su carga cuando el motor vuelve a responder. Si ya hay
un modelo activo o hay una operación en curso, espera. Los reintentos de carga
se espacian al menos un minuto. Descargar o detener el modelo desde el add-on
cancela su recuperación. Desactiva `restore_last_model` para suspender esta
función. El monitor de Windows sigue siendo el encargado de arrancar el motor.

## Actividad del motor

El panel conserva los últimos 40 eventos observados desde Home Assistant, incluso
si se reinicia el add-on. Una reconexión indica que el motor volvió a responder.
El add-on no puede distinguir un reinicio de Windows de un corte de red.
Una carga se confirma cuando la API indica que el modelo está activo.
El historial empieza a registrarse al actualizar el add-on.

La conexión se comprueba mediante `/api/session`; dos fallos consecutivos
registran una desconexión. Si la telemetría se retrasa, el panel conserva la
última lectura y desactiva los controles hasta disponer de datos nuevos.

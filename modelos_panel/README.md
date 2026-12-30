# Panel de modelos

Proxy con ingress de Home Assistant hacia el Panel de modelos que corre en el PC
(GPU, Basalt, Glimmer). El acceso queda tras el login de HA y solo para
administradores (`panel_admin`). El puerto del add-on no se publica fuera.

El proxy añade la cabecera `X-Panel-Token` con el token de las opciones; el
backend del PC debe exigirlo en todas las rutas y el firewall de Windows solo
debe aceptar el puerto del panel desde la IP de Home Assistant.

Opciones: `pc_host` (IP LAN del PC), `pc_port` (8765) y `token` (secreto
compartido con el backend del PC).

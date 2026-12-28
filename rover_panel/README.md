# Rover Panel

Panel HTML servido tras el login de Home Assistant mediante ingress, con
entrada propia en el menú lateral.

El add-on es solo el servidor: el HTML del panel **no** va en este
repositorio. Vive en la carpeta privada de configuración del add-on,
fuera de `config/www`, así que no es accesible por `/local/` sin sesión.

## Uso

1. Instala el add-on y arráncalo.
2. Deja tu HTML como `panel.html` en la carpeta de configuración
   del add-on (en `app_configs/`, la carpeta creada para este add-on).
3. Abre «Rover Panel» en el menú lateral. Editar el HTML actualiza el
   panel sin reconstruir el add-on.

No incrustes tokens de Home Assistant en el HTML: usa el token de la
sesión del usuario (`hassTokens` del frontend padre).

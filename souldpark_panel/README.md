# Sould Park

Panel HTML servido tras el login de Home Assistant mediante ingress, con
entrada propia en el menú lateral.

El add-on es solo el servidor: el HTML del panel **no** va en este
repositorio. Vive en la carpeta privada de configuración del add-on
(`app_configs/souldpark_panel/SouldPark.html`), fuera de `config/www`,
así que no es accesible por `/local/` sin sesión.

## Uso

1. Instala el add-on y arráncalo.
2. Deja tu HTML como `SouldPark.html` en la carpeta de configuración
   del add-on (`app_configs/souldpark_panel/`).
3. Abre «Sould Park» en el menú lateral. Editar el HTML actualiza el
   panel sin reconstruir el add-on.

No incrustes tokens de Home Assistant en el HTML: usa el token de la
sesión del usuario (`hassTokens` del frontend padre).

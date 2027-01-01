## 3.3.1

- Comprueba la conexión mediante `/api/session` y exige dos fallos consecutivos.
- Conserva el último estado válido mientras la telemetría está retrasada.
- Distingue un modelo que sigue activo de una carga confirmada.

## 3.3.0

- Historial de desconexiones, reconexiones y cargas confirmadas en el panel.

## 3.2.0

- Recupera el último modelo tras volver a conectar con el motor de Windows.
- Guarda el modelo en los datos persistentes del add-on y respeta las descargas manuales.

# Changelog

## 1.1.0
- Interfaz orbital mobile-first servida desde el add-on; el PC solo aporta el motor vía /api con token.

## 1.0.0
- Proxy ingress al Panel de modelos del PC con token secreto y panel solo admin.

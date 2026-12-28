# Changelog

## 1.3.0

- Estado compartido: `lastPlayed` por máquina para la sección
  Recientes del panel.

## 1.2.0

- Estado compartido ampliado: favoritos por máquina (con marca de
  tiempo, se puede desfavoritar) y reinicio de contadores para todos
  los clientes (`playsResetAt`).

## 1.1.0

- Estado compartido entre clientes: `GET/POST /state` guarda el último
  ID detectado, los contadores por máquina y los IDs propios en
  `/data/state.json`, fusionando por máximos y unión.

## 1.0.0

- Primera versión: servidor mínimo con ingress que sirve `panel.html`
  desde la carpeta privada del add-on.

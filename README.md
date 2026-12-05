# Car Plate API na Vercel

API de consulta de placa via APIBrasil (rota por créditos, tipo fipe).
O token fica na variável de ambiente `APIBRASIL_TOKEN` na Vercel —
nunca no código nem no GitHub.

- `GET /` → {"status": "API Online"}
- `GET /search?p=FMB3F30` → {"data": {"Marca", "Modelo", "Ano", "Cor", ...}}

Custa R$ 0,06 por placa nova. O V8PRO guarda o veículo no Firestore,
então cada placa só é consultada 1 vez.

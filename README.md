# API de placa + preço na internet do V8PRO (Vercel) — v5.7.1

Consulta de placa via APIBrasil (rota por créditos, tipo fipe),
**só para cliente logado com assinatura ativa**. Guia completo:
`../SEGURANCA-API-PLACA.md` e `../SEGURANCA-INTEGRACAO-FRONTEND.md`.

- `GET /` → `{"status": "ok"}` (público, sem detalhe)
- `GET /search?p=ABC1D23` com header
  `Authorization: Bearer <ID token do Firebase>` →
  `{"data": {"Marca", "Modelo", "Ano Modelo", "Cor", "UF", ...}}`
  **sem chassi e sem cidade/município**.
- Sem token → 401 · assinatura inativa → 403 · placa inválida → 400 ·
  não encontrada → 404 · limite → 429 (com `Retry-After`).
  Erro sempre `{"erro": "mensagem em PT-BR"}`.

Proteções: ID token verificado com as chaves públicas do Google
(sem segredo no servidor), assinatura conferida em `users/{email}`
com o token do próprio usuário, limite por usuário/IP, teto diário
de consultas pagas, cache de 7 dias no servidor, CORS só para os
domínios do V8PRO.

Variáveis de ambiente na Vercel (valores nunca no código/Git):
`APIBRASIL_TOKEN` (obrigatória), `FIREBASE_PROJECT_ID`,
`FIRESTORE_DATABASE`, `CORS_ORIGINS`, `VERIFICAR_ASSINATURA`,
`PLATE_RATE_USUARIO_HORA`, `PLATE_RATE_IP_HORA`,
`PLATE_RATE_PAGA_USUARIO_HORA`, `PLATE_TETO_DIARIO`,
`PLATE_CACHE_TTL_SEG`. Padrões e deploy no guia acima.

## Preço na internet (item 12, novo na v5.7.1)
- `GET /price-search?q=Amortecedor+Traseiro&veiculo=Chevrolet+Prisma`
  com o mesmo Bearer do Firebase → `{"data": {"encontrado", "media",
  "min", "max", "mediana", "count", "origem", "fontes":[{titulo, loja,
  preco, url, fonte:"internet"}]}}`. Média só com ≥3 anúncios válidos;
  abaixo disso `encontrado:false` e `media:null` (nunca inventa preço).
- Provedor por `PRICE_PROVIDER`: `tavily` (padrão, chave
  `TAVILY_API_KEY`, 1.000 buscas grátis/mês sem cartão) ou `serper`
  (chave `SERPER_API_KEY`, Google Shopping, 2.500 grátis uma vez).
  Sem chave → 503 `codigo=preco_internet_desligado` (frontend usa só
  a Rede V8PRO). Pesquisa e termos: `../../preco-internet-pesquisa-18dez.md`;
  ativação: `../GUIA-ATIVACAO-PRECO-INTERNET.md`; frontend:
  `../PRICE-AI-PATCH.md`.
- Travas: login + assinatura, `PRICE_RATE_USUARIO_HORA` (60),
  `PRICE_RATE_IP_HORA` (120), `PRICE_RATE_PAGA_USUARIO_HORA` (20),
  `PRICE_TETO_DIARIO` (30 — protege o plano grátis),
  `PRICE_CACHE_TTL_SEG` (24h; sem resultado, 6h).

Testes (sem rede, sem gastar crédito):
`python -m unittest discover -s tests -v`

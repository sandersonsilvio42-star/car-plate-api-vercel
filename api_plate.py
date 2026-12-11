"""Consulta de placa via APIBrasil (rota por créditos).

Por que APIBrasil e não raspagem:
- Todos os sites grátis de consulta de placa (keplaca, placafipe,
  placaipva, buscaplacas, placamaster, buscasim, fipeplaca, clicarros,
  consultarplaca) passaram a bloquear robôs com Cloudflare/Turnstile
  em 2026. A raspagem não funciona mais de forma confiável.

Como funciona:
- Endpoint: POST https://gateway.apibrasil.io/api/v2/consulta/veiculos/credits
- Auth: só o header Authorization: Bearer <token> (rota por créditos
  NÃO usa DeviceToken).
- Corpo: {"tipo": "fipe", "placa": "FMB3F30"}
  (o tipo veiculos-dados-v1 é exclusivo para contas PJ; a conta do
  Sanderson é PF, então o tipo "fipe" é o que funciona — e ainda traz
  marca, modelo, ano, cor, cidade, UF, chassi e valor FIPE).
- Custa 1 crédito por consulta. O token fica na variável de ambiente
  APIBRASIL_TOKEN no Render (nunca no código nem no GitHub).
- ATENÇÃO: a API pode responder HTTP 200 com "error": true. Sempre
  conferir error === False antes de ler "data".
- Com homolog=true a API responde de uma base fixa SEM cobrar, para
  testar a integração sem gastar crédito.
- O V8PRO já guarda o veículo consultado no Firestore do tenant
  (veiculos/{placa}), então cada placa custa 1 crédito só na primeira
  vez; nas próximas buscas o dado vem do cache, sem nova consulta.
"""

import os
import re
import requests

GATEWAY = "https://gateway.apibrasil.io/api/v2/consulta/veiculos/credits"

_PLACA_RE = re.compile(r"^[A-Z]{3}\d[A-Z0-9]\d{2}$")


def normalizar_placa(placa: str) -> str:
    """Aceita ABC1234, ABC-1234 e ABC1D23; devolve só letras/números."""
    limpa = re.sub(r"[^A-Za-z0-9]", "", placa or "").upper()
    if not _PLACA_RE.match(limpa):
        raise ValueError(f"Placa inválida: {placa}")
    return limpa


def fetch_data(query: str) -> dict:
    """Consulta a placa na APIBrasil e devolve os dados no formato
    que o V8PRO espera (Marca, Modelo, Ano, Cor, Cidade, UF)."""
    placa = normalizar_placa(query)

    token = os.environ.get("APIBRASIL_TOKEN", "").strip()
    if not token:
        raise RuntimeError("APIBRASIL_TOKEN não configurado no servidor")

    homolog = os.environ.get("APIBRASIL_HOMOLOG", "false").lower() == "true"

    resp = requests.post(
        GATEWAY,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        json={"tipo": "fipe", "placa": placa, "homolog": homolog},
        timeout=20,
    )

    if resp.status_code == 402:
        raise RuntimeError("Saldo insuficiente na APIBrasil (HTTP 402)")
    if resp.status_code in (401, 403):
        raise RuntimeError("Token da APIBrasil inválido ou ausente (HTTP %s)" % resp.status_code)

    corpo = resp.json()
    # A API pode responder 200 com error=true: nunca confiar só no HTTP.
    if resp.status_code != 200 or corpo.get("error", True):
        raise RuntimeError(corpo.get("message") or f"HTTP {resp.status_code}")

    # tipo "fipe": data.data[] tem os modelos candidatos (principal=true
    # é o mais provável) e data.veiculo tem cor/cidade/UF/chassi.
    candidatos = (corpo.get("data") or {}).get("data") or []
    principal = next((c for c in candidatos if c.get("principal")), candidatos[0] if candidatos else None)
    veiculo = (corpo.get("data") or {}).get("veiculo") or {}
    if not principal:
        raise RuntimeError("Placa nao encontrada na base FIPE")

    return {
        "Marca": principal.get("marca") or "",
        "Modelo": principal.get("modelo") or "",
        "Ano": str(principal.get("anoModelo") or ""),
        "Ano Modelo": str(principal.get("anoModelo") or ""),
        "Ano Fabricacao": str(principal.get("anoFabricacao") or ""),
        "Cor": veiculo.get("cor") or "",
        "Cidade": veiculo.get("municipio") or "",
        "Município": veiculo.get("municipio") or "",
        "UF": veiculo.get("uf") or "",
        "Cilindrada": str(veiculo.get("cilindradas") or ""),
        "Combustivel": veiculo.get("combustivel") or "",
        "Chassi": veiculo.get("chassi") or "",
        # v5.4.0: potência (CV) para o modal de detalhe do veículo —
        # a APIBrasil devolve "potencia" no objeto veiculo (ex.: 106).
        "Potencia": veiculo.get("potencia") or "",
        "Valor FIPE": principal.get("valor"),
        "Codigo FIPE": principal.get("codigoFipe") or "",
    }

"""Autenticação da API de placa — sem nenhum segredo no servidor.

1) ID token do Firebase Auth: verificado com as chaves PÚBLICAS do
   Google (JWKS do securetoken), conferindo assinatura RS256, `aud`
   (projeto), `iss`, validade e `sub`. Não precisa de service account
   nem de firebase-admin para isto.
2) Assinatura ativa: lida via REST do Firestore USANDO O TOKEN DO
   PRÓPRIO USUÁRIO (as regras deixam o dono ler o próprio
   users/{email}). Bloqueado/expirado/sem cadastro não gasta crédito
   de placa. Também sem segredo: quem prova quem é, é o token dele.
"""
import json
import os
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import jwt
import requests
from jwt.algorithms import RSAAlgorithm

JWKS_URL = ("https://www.googleapis.com/service_accounts/v1/jwk/"
            "securetoken@system.gserviceaccount.com")

_cache_chaves = {"chaves": {}, "expira_em": 0.0}


def _baixar_chaves():
    resp = requests.get(JWKS_URL, timeout=5)
    resp.raise_for_status()
    chaves = {}
    for jwk in resp.json().get("keys", []):
        kid = jwk.get("kid")
        if kid:
            chaves[kid] = RSAAlgorithm.from_jwk(json.dumps(jwk))
    if not chaves:
        raise ValueError("Nenhuma chave pública do Firebase disponível")
    # Cache de 1h (o Google gira as chaves; kid novo força recarga).
    _cache_chaves["chaves"] = chaves
    _cache_chaves["expira_em"] = time.time() + 3600
    return chaves


def _chave_por_kid(kid):
    if time.time() >= _cache_chaves["expira_em"] or \
            kid not in _cache_chaves["chaves"]:
        _baixar_chaves()
    chave = _cache_chaves["chaves"].get(kid)
    if chave is None:
        raise ValueError("Token com chave desconhecida")
    return chave


def verificar_id_token(token, project_id=None):
    """Valida o ID token e devolve os claims. ValueError se inválido."""
    project_id = project_id or os.environ.get(
        "FIREBASE_PROJECT_ID", "orcamentooficina-dc826")
    if not token or not isinstance(token, str):
        raise ValueError("Token ausente")
    try:
        cabecalho = jwt.get_unverified_header(token)
    except Exception:
        raise ValueError("Token inválido")
    if cabecalho.get("alg") != "RS256" or not cabecalho.get("kid"):
        raise ValueError("Token inválido")
    chave = _chave_por_kid(cabecalho["kid"])
    try:
        claims = jwt.decode(
            token,
            key=chave,
            algorithms=["RS256"],
            audience=project_id,
            issuer="https://securetoken.google.com/" + project_id,
            leeway=60,
            options={"require": ["exp", "iat", "aud", "iss", "sub"]},
        )
    except jwt.PyJWTError:
        raise ValueError("Token inválido ou expirado")
    if not claims.get("sub"):
        raise ValueError("Token inválido")
    return claims


def _valor_campo(campo):
    if not isinstance(campo, dict):
        return None
    for tipo in ("integerValue", "booleanValue", "stringValue",
                 "timestampValue", "doubleValue"):
        if tipo in campo:
            valor = campo[tipo]
            return int(valor) if tipo == "integerValue" else valor
    return None


def _parse_timestamp(valor):
    if not isinstance(valor, str):
        return None
    try:
        parsed = datetime.fromisoformat(valor.replace("Z", "+00:00"))
    except ValueError:
        return None
    # Sem fuso = não é timestamp do Firestore (texto solto): não vale.
    return parsed if parsed.tzinfo is not None else None


def _timestamp_campo(campos, nome):
    """Só aceita timestampValue de verdade (stringValue não libera,
    igual às regras do Firestore)."""
    campo = campos.get(nome)
    if not isinstance(campo, dict) or "timestampValue" not in campo:
        return None
    return _parse_timestamp(campo["timestampValue"])


def assinatura_ativa_do_doc(campos, agora=None, email_verificado=False):
    """Mesma lógica das regras do Firestore (users/{email})."""
    agora = agora or datetime.now(timezone.utc)
    ativo = _valor_campo(campos.get("ativo"))
    if ativo not in (1, True):
        return False
    bloqueado = _valor_campo(campos.get("bloqueado"))
    if bloqueado in (1, True):
        return False
    status = _valor_campo(campos.get("status"))
    if status in ("bloqueado", "excluido", "cancelado", "inativo",
                  "suspenso"):
        return False
    reset = _valor_campo(campos.get("reset_obrigatorio"))
    if reset in (1, True):
        return False
    # auto_cadastro sem e-mail verificado nao consulta placa paga
    # (claim do token; campo do doc o cliente poderia forjar)
    if _valor_campo(campos.get("origem")) == "auto_cadastro" \
            and not email_verificado:
        return False
    for campo in ("expira_em", "pago_ate", "trial_fim"):
        if campo in campos:
            fim = _timestamp_campo(campos, campo)
            return fim is not None and agora < fim
    criacao = _timestamp_campo(campos, "data_criacao")
    if criacao is None:
        return False
    return agora < criacao + timedelta(days=30)


def verificar_assinatura(email, id_token, email_verificado=False,
                        project_id=None, database=None):
    """True se users/{email} existe e está ativo/dentro do prazo.

    Usa o token do usuário (regras: dono lê o próprio doc). Erro de
    rede/servidor levanta RuntimeError — quem chama decide (a API
    fecha a porta com 503, nunca libera sem conferir).
    """
    project_id = project_id or os.environ.get(
        "FIREBASE_PROJECT_ID", "orcamentooficina-dc826")
    database = database or os.environ.get(
        "FIRESTORE_DATABASE", "orcamentooficina")
    url = ("https://firestore.googleapis.com/v1/projects/%s/databases/%s"
           "/documents/users/%s" % (project_id, database,
                                    quote(email, safe="")))
    resp = requests.get(
        url, headers={"Authorization": "Bearer " + id_token}, timeout=5)
    if resp.status_code == 404:
        return False
    if resp.status_code != 200:
        raise RuntimeError("Firestore respondeu HTTP %s" % resp.status_code)
    campos = resp.json().get("fields") or {}
    return assinatura_ativa_do_doc(campos,
                                   email_verificado=bool(email_verificado))

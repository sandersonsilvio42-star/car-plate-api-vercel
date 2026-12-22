"""API de placa + preço na internet do V8PRO (Vercel) — v5.8.0.

O que mudou (QA J2/A24/D4): a consulta NÃO é mais pública.
- Exige login: header `Authorization: Bearer <ID token do Firebase>`
  (verificado com as chaves públicas do Google, sem segredo aqui).
- Só cliente com assinatura ativa consulta (users/{email} via REST
  com o token do próprio usuário; admin passa direto).
- Limite de uso por usuário e por IP + teto diário de consultas
  pagas (protege o saldo da APIBrasil).
- Cache no servidor: placa repetida não gasta crédito de novo.
- Resposta sem chassi e sem cidade/município (dado sensível que o
  orçamento não precisa). UF continua.
- CORS só para os domínios do V8PRO (CORS_ORIGINS).
- Erros em PT-BR, sem vazar detalhe interno.

Limite honesto: limite/cache são em memória, por instância da
Vercel (best-effort). O freio principal continua sendo login +
assinatura + cache do Firestore no frontend. Ver
SEGURANCA-API-PLACA.md na pasta v5.7.0.
"""
import logging
import os
import time
from collections import OrderedDict, deque
from datetime import datetime, timezone

from flask import Flask, jsonify, request

from api_plate import fetch_data, normalizar_placa
from auth_firebase import verificar_assinatura, verificar_id_token
from price_search import (PrecoChaveRecusada, PrecoIndisponivel,
                          PrecoNaoConfigurado, buscar_preco_internet,
                          chave_cache_preco, normalizar_consulta,
                          preco_internet_configurado)

log = logging.getLogger("plate-api")

ORIGENS_PADRAO = ("https://orcamentooficina-dc826.web.app,"
                  "https://v8pro.vercel.app")
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "tecsanderson42@gmail.com")

# Campos que nunca saem daqui, mesmo se a APIBrasil devolver.
_CAMPOS_SENSIVEIS = {"chassi", "cidade", "municipio", "município"}


def _env_int(nome, padrao):
    try:
        return int(os.environ.get(nome, padrao))
    except (TypeError, ValueError):
        return padrao


def ttl_cache_preco_seg(encontrado):
    """TTL do cache de preço (lido a cada pedido, sem redeploy p/ mudar
    o valor depois de ajustado na Vercel + redeploy da env).

    Com referência: PRICE_CACHE_TTL_DIAS, padrão 7 dias (referência
    velha renova na próxima lupa). PRICE_CACHE_TTL_SEG, se definido,
    manda (compatibilidade com a v5.7.1). Sem resultado: 6h por
    padrão (PRICE_CACHE_SEM_RESULTADO_TTL_SEG) — peça sem anúncio
    hoje pode ter anúncio amanhã, não fica travada 7 dias.
    """
    if not encontrado:
        ttl = _env_int("PRICE_CACHE_SEM_RESULTADO_TTL_SEG", 6 * 3600)
        return ttl if ttl >= 0 else 6 * 3600
    if os.environ.get("PRICE_CACHE_TTL_SEG"):
        ttl = _env_int("PRICE_CACHE_TTL_SEG", 7 * 24 * 3600)
        return ttl if ttl >= 0 else 7 * 24 * 3600
    dias = _env_int("PRICE_CACHE_TTL_DIAS", 7)
    return dias * 24 * 3600 if dias >= 0 else 7 * 24 * 3600


def filtrar_resposta(dados):
    return {k: v for k, v in (dados or {}).items()
            if str(k).strip().lower() not in _CAMPOS_SENSIVEIS}


class Limitador:
    """Janela deslizante em memória: chave -> horários das chamadas."""

    def __init__(self, relogio):
        self._relogio = relogio
        self._chamadas = {}

    def pode(self, chave, limite, janela_seg):
        """(ok, espera) sem registrar — p/ conferir dois tetos antes
        de queimar qualquer um dos dois."""
        agora = self._relogio()
        fila = self._chamadas.setdefault(chave, deque())
        while fila and fila[0] <= agora - janela_seg:
            fila.popleft()
        if len(fila) >= limite:
            espera = int(fila[0] + janela_seg - agora) + 1
            return False, max(espera, 1)
        return True, 0

    def registrar(self, chave, janela_seg=86400):
        agora = self._relogio()
        self._chamadas.setdefault(chave, deque()).append(agora)
        if len(self._chamadas) > 10000:  # não crescer sem fim
            self._chamadas = {k: v for k, v in self._chamadas.items()
                              if v and v[-1] > agora - janela_seg}

    def permitir(self, chave, limite, janela_seg):
        """(ok, segundos_para_tentar_de_novo). Registra se ok."""
        ok, espera = self.pode(chave, limite, janela_seg)
        if ok:
            self.registrar(chave, janela_seg)
        return ok, espera


def create_app(verificar_token=None, buscar_placa=None,
               conferir_assinatura=None, relogio=None, buscar_preco=None,
               preco_configurado=None):
    verificar_token = verificar_token or verificar_id_token
    buscar_placa = buscar_placa or fetch_data
    if preco_configurado is None:
        # Busca injetada (teste) já decide sozinha; busca real confere
        # a chave no ambiente antes de queimar teto.
        preco_configurado = (lambda: True) if buscar_preco \
            else preco_internet_configurado
    buscar_preco = buscar_preco or buscar_preco_internet
    conferir_assinatura = conferir_assinatura or verificar_assinatura
    relogio = relogio or time.time

    app = Flask(__name__)
    limitador = Limitador(relogio)
    cache = OrderedDict()          # placa -> (expira_em, dados)
    cache_preco = OrderedDict()    # consulta -> (expira_em, dados)
    cache_assinatura = {}          # email -> (expira_em, ativa)
    cache_ttl = _env_int("PLATE_CACHE_TTL_SEG", 7 * 24 * 3600)
    cache_max = _env_int("PLATE_CACHE_MAX", 5000)
    verificar_assin = os.environ.get(
        "VERIFICAR_ASSINATURA", "true").lower() == "true"
    origens = {o.strip() for o in os.environ.get(
        "CORS_ORIGINS", ORIGENS_PADRAO).split(",") if o.strip()}

    def erro(status, mensagem, retry_after=None, codigo=None):
        corpo = {"erro": mensagem}
        if codigo:
            corpo["codigo"] = codigo
        resp = jsonify(corpo)
        resp.status_code = status
        if retry_after:
            resp.headers["Retry-After"] = str(retry_after)
        return resp

    @app.after_request
    def _cors(resp):
        origem = request.headers.get("Origin", "")
        if origem in origens:
            resp.headers["Access-Control-Allow-Origin"] = origem
            resp.headers["Vary"] = "Origin"
            resp.headers["Access-Control-Allow-Headers"] = \
                "Authorization, Content-Type"
            resp.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
            resp.headers["Access-Control-Max-Age"] = "86400"
        return resp

    @app.route("/", methods=["GET"])
    def home():
        return jsonify({"status": "ok"}), 200

    def _ip_cliente():
        if os.environ.get("TRUST_PROXY", "true").lower() == "true":
            encaminhado = request.headers.get("X-Forwarded-For", "")
            if encaminhado:
                return encaminhado.split(",")[0].strip()
        return request.remote_addr or "sem-ip"

    def _assinatura_ok(email, token, email_verificado=False):
        if not verificar_assin or email == ADMIN_EMAIL:
            return True
        agora = relogio()
        guardado = cache_assinatura.get(email)
        if guardado and guardado[0] > agora:
            return guardado[1]
        try:
            ativa = conferir_assinatura(email, token, email_verificado)
        except TypeError:  # conferidor antigo (2 args) em teste/legado
            ativa = conferir_assinatura(email, token)
        cache_assinatura[email] = (agora + 300, bool(ativa))
        return bool(ativa)

    @app.route("/search", methods=["GET", "OPTIONS"])
    def search_plate():
        if request.method == "OPTIONS":
            return ("", 204)

        # 1) Login obrigatório (ID token do Firebase).
        cabecalho = request.headers.get("Authorization", "")
        token = cabecalho[7:].strip() if cabecalho.lower().startswith(
            "bearer ") else ""
        if not token:
            return erro(401, "Faça login no V8PRO para consultar a placa.")
        try:
            claims = verificar_token(token)
        except Exception:
            return erro(401, "Sessão expirada ou inválida. "
                             "Saia e entre de novo no V8PRO.")
        email = str(claims.get("email") or "").lower()
        usuario = email or str(claims.get("sub") or "sem-usuario")

        # 2) Limite por usuário e por IP (antes de gastar qualquer coisa).
        ok, espera = limitador.permitir(
            "u:" + usuario, _env_int("PLATE_RATE_USUARIO_HORA", 120), 3600)
        if not ok:
            return erro(429, "Muitas consultas em pouco tempo. "
                             "Aguarde um pouco e tente de novo.", espera)
        ok, espera = limitador.permitir(
            "ip:" + _ip_cliente(), _env_int("PLATE_RATE_IP_HORA", 240), 3600)
        if not ok:
            return erro(429, "Muitas consultas em pouco tempo. "
                             "Aguarde um pouco e tente de novo.", espera)

        # 3) Placa válida antes de qualquer chamada paga.
        try:
            placa = normalizar_placa(request.args.get("p", ""))
        except ValueError:
            return erro(400, "Placa inválida. Confira e tente de novo "
                             "(ex.: ABC1234 ou ABC1D23).")

        # 4) Cache do servidor: repetida não custa crédito.
        agora = relogio()
        guardado = cache.get(placa)
        if guardado and guardado[0] > agora:
            cache.move_to_end(placa)
            resp = jsonify({"data": guardado[1]})
            resp.headers["X-Cache"] = "hit"
            return resp, 200

        # 5) Assinatura ativa (só quem vai gastar crédito confere).
        try:
            if not _assinatura_ok(email, token,
                                  bool(claims.get("email_verified"))):
                return erro(403, "Sua assinatura não está ativa. "
                                 "Fale com o suporte do V8PRO.")
        except Exception:
            log.warning("falha ao conferir assinatura")
            return erro(503, "Não consegui conferir seu acesso agora. "
                             "Tente de novo em instantes.")

        # 6) Freio de custo: por usuário/hora e teto do dia.
        ok, espera = limitador.permitir(
            "paga:" + usuario,
            _env_int("PLATE_RATE_PAGA_USUARIO_HORA", 30), 3600)
        if not ok:
            return erro(429, "Limite de consultas novas por hora "
                             "atingido. Placas já consultadas continuam "
                             "funcionando.", espera)
        ok, espera = limitador.permitir(
            "paga:global", _env_int("PLATE_TETO_DIARIO", 1000), 86400)
        if not ok:
            return erro(429, "Limite diário de consultas atingido. "
                             "Tente amanhã ou cadastre manualmente.",
                        espera)

        # 7) Consulta paga (APIBrasil), resposta filtrada.
        try:
            resultado = buscar_placa(placa)
        except ValueError:
            return erro(400, "Placa inválida. Confira e tente de novo.")
        except Exception as exc:
            # Sem vazar detalhe interno/token; placa mascarada no log.
            log.warning("consulta falhou placa=%s*** erro=%s",
                        placa[:3], type(exc).__name__)
            if "não encontrada" in str(exc).lower() or \
                    "nao encontrada" in str(exc).lower():
                return erro(404, "Placa não encontrada. "
                                 "Cadastre o veículo manualmente.")
            return erro(502, "Serviço de placas indisponível no momento. "
                             "Cadastre o veículo manualmente ou tente "
                             "de novo em instantes.")
        if not resultado or not resultado.get("Modelo"):
            return erro(404, "Placa não encontrada. "
                             "Cadastre o veículo manualmente.")
        dados = filtrar_resposta(resultado)
        cache[placa] = (agora + cache_ttl, dados)
        while len(cache) > cache_max:
            cache.popitem(last=False)
        resp = jsonify({"data": dados})
        resp.headers["X-Cache"] = "miss"
        return resp, 200

    @app.route("/price-search", methods=["GET", "OPTIONS"])
    def search_price():
        """Preço médio de referência na internet (lupa do carrinho).

        Mesmas travas da placa: login + assinatura ativa + limites +
        cache. Cache por peça+modelo normalizados (nunca placa):
        mesma peça em carros iguais, de placas diferentes, é 1
        chamada ao provedor dentro do TTL (padrão 7 dias,
        PRICE_CACHE_TTL_DIAS); a segunda lupa puxa do histórico com
        cache_hit=true e a data original em consultado_em.
        Teto diário padrão de 30 buscas pagas (janela de 24h) protege
        o plano gratuito do provedor (Tavily: 1.000 créditos/mês).
        Sem chave -> 503 codigo=preco_internet_desligado, sem queimar
        teto (frontend usa só a Rede V8PRO, sem erro p/ o usuário).
        Chave recusada -> 503 codigo=preco_internet_chave_recusada.
        """
        if request.method == "OPTIONS":
            return ("", 204)
        cabecalho = request.headers.get("Authorization", "")
        token = cabecalho[7:].strip() if cabecalho.lower().startswith(
            "bearer ") else ""
        if not token:
            return erro(401, "Faça login no V8PRO para pesquisar preços.")
        try:
            claims = verificar_token(token)
        except Exception:
            return erro(401, "Sessão expirada ou inválida. "
                             "Saia e entre de novo no V8PRO.")
        email = str(claims.get("email") or "").lower()
        usuario = email or str(claims.get("sub") or "sem-usuario")

        ok, espera = limitador.permitir(
            "preco-u:" + usuario,
            _env_int("PRICE_RATE_USUARIO_HORA", 60), 3600)
        if not ok:
            return erro(429, "Muitas pesquisas de preço em pouco tempo. "
                             "Aguarde um pouco e tente de novo.", espera)
        ok, espera = limitador.permitir(
            "preco-ip:" + _ip_cliente(),
            _env_int("PRICE_RATE_IP_HORA", 120), 3600)
        if not ok:
            return erro(429, "Muitas pesquisas de preço em pouco tempo. "
                             "Aguarde um pouco e tente de novo.", espera)

        try:
            consulta = normalizar_consulta(request.args.get("q", ""),
                                           request.args.get("veiculo", ""))
        except ValueError:
            return erro(400, "Descreva a peça para pesquisar o preço "
                             "(ex.: Amortecedor Traseiro Prisma).")

        try:
            if not _assinatura_ok(email, token,
                                  bool(claims.get("email_verified"))):
                return erro(403, "Sua assinatura não está ativa. "
                                 "Fale com o suporte do V8PRO.")
        except Exception:
            log.warning("falha ao conferir assinatura (preço)")
            return erro(503, "Não consegui conferir seu acesso agora. "
                             "Tente de novo em instantes.")

        agora = relogio()
        chave_cache = chave_cache_preco(consulta)
        guardado = cache_preco.get(chave_cache)
        if guardado and guardado[0] > agora:
            cache_preco.move_to_end(chave_cache)
            dados = dict(guardado[1])
            dados["cache_hit"] = True
            dados["cache_expira_em"] = datetime.fromtimestamp(
                guardado[0], timezone.utc).isoformat()
            resp = jsonify({"data": dados})
            resp.headers["X-Cache"] = "hit"
            return resp, 200

        # Sem chave: desligado honesto ANTES dos tetos — tentar de
        # novo não pode virar 429 nem esconder o estado real.
        if not preco_configurado():
            return erro(503, "Pesquisa de preço na internet ainda não "
                             "ativada.", codigo="preco_internet_desligado")

        # Confere os dois tetos antes de registrar qualquer um:
        # bater no limite da oficina não queima o teto global (e
        # vice-versa). Tentativa que chega ao provedor conta no
        # teto mesmo se ele falhar — freio conservador do crédito.
        ok, espera = limitador.pode(
            "preco-paga:" + usuario,
            _env_int("PRICE_RATE_PAGA_USUARIO_HORA", 20), 3600)
        if not ok:
            return erro(429, "Limite de pesquisas novas por hora "
                             "atingido. Peças já pesquisadas continuam "
                             "funcionando.", espera)
        ok, espera = limitador.pode(
            "preco-paga:global",
            _env_int("PRICE_TETO_DIARIO", 30), 86400)
        if not ok:
            return erro(429, "Limite diário de pesquisas na internet "
                             "atingido. A Rede V8PRO continua "
                             "funcionando.", espera)
        limitador.registrar("preco-paga:" + usuario, 3600)
        limitador.registrar("preco-paga:global", 86400)

        try:
            dados = buscar_preco(consulta)
        except PrecoNaoConfigurado:
            return erro(503, "Pesquisa de preço na internet ainda não "
                             "ativada.", codigo="preco_internet_desligado")
        except PrecoChaveRecusada:
            log.warning("chave do provedor de preço recusada")
            return erro(503, "A chave da pesquisa de preço na internet "
                             "foi recusada. Avise o suporte do V8PRO.",
                        codigo="preco_internet_chave_recusada")
        except PrecoIndisponivel:
            return erro(502, "Pesquisa de preço na internet "
                             "indisponível no momento.")
        except Exception as exc:
            log.warning("preço falhou erro=%s", type(exc).__name__)
            return erro(502, "Pesquisa de preço na internet "
                             "indisponível no momento.")
        if not isinstance(dados, dict):
            return erro(502, "Pesquisa de preço na internet "
                             "indisponível no momento.")
        # Achou: TTL padrão 7 dias. Não achou: 6h (ver
        # ttl_cache_preco_seg). Guarda média/fontes/data originais;
        # no hit, consultado_em continua sendo o da busca real.
        ttl = ttl_cache_preco_seg(bool(dados.get("encontrado")))
        cache_preco[chave_cache] = (agora + ttl, dados)
        while len(cache_preco) > _env_int("PRICE_CACHE_MAX", 2000):
            cache_preco.popitem(last=False)
        saida = dict(dados)
        saida["cache_hit"] = False
        saida["cache_expira_em"] = datetime.fromtimestamp(
            agora + ttl, timezone.utc).isoformat()
        resp = jsonify({"data": saida})
        resp.headers["X-Cache"] = "miss"
        return resp, 200

    @app.errorhandler(404)
    def _nao_encontrado(_e):
        return erro(404, "Endereço não encontrado.")

    @app.errorhandler(405)
    def _metodo(_e):
        return erro(405, "Método não permitido.")

    return app


app = create_app()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="127.0.0.1", port=port, debug=False)

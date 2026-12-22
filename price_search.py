"""Preço de referência na internet (item 12) — sem raspagem própria.

Provedores (variável PRICE_PROVIDER):
- "tavily" (padrão): Tavily Search API. Plano gratuito recorrente de
  1.000 créditos/mês sem cartão (pesquisa de 18/12/2026); busca básica
  = 1 crédito. Devolve título/URL/trecho; o preço é extraído do trecho
  com filtros conservadores (parcela/frete/kit/usado fora).
- "serper": Serper Google Shopping (preço estruturado). 2.500 consultas
  grátis UMA vez no cadastro; depois pacote pago. É um terceiro que lê
  o Google Shopping — ver ressalva jurídica no relatório de pesquisa.

Regras de honestidade:
- Nenhum preço é inventado: só entra valor literal de anúncio/trecho,
  sempre com título, loja/domínio e link da fonte.
- Média só com >= 3 amostras válidas de fontes distintas; abaixo disso
  devolve encontrado=False (o frontend mostra só a Rede V8PRO).
- Outliers grosseiros (kit, par, erro de leitura) são cortados pela
  mediana antes da média; min/max são das amostras que restaram.
- Sem chave configurada: levanta PrecoNaoConfigurado e a rota responde
  503 com código próprio — o frontend cai para a Rede em silêncio.
- Chave recusada pelo provedor (401/403) NÃO é "desligado": levanta
  PrecoChaveRecusada para o erro aparecer e a chave ser corrigida.

Cache (na rota, main.py): chave é peça+modelo normalizados
(chave_cache_preco) — NUNCA a placa. Placa que vier na consulta é
removida antes de buscar e de cachear: mesma peça no mesmo modelo,
de placas diferentes, é 1 chamada só ao provedor dentro do TTL
(padrão 7 dias, PRICE_CACHE_TTL_DIAS; ver GUIA-TAVILY-V580.md).
"""
import os
import re
import statistics
import unicodedata
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests

TAVILY_URL = "https://api.tavily.com/search"
SERPER_URL = "https://google.serper.dev/shopping"

MIN_AMOSTRAS = 3
PRECO_MIN, PRECO_MAX = 1.0, 100000.0

_STOP = {"de", "do", "da", "dos", "das", "para", "com", "sem", "em",
         "no", "na", "nos", "nas", "um", "uma", "e", "ou", "a", "o"}
# Anúncio que não é a peça avulsa pedida (só exclui se a busca não pediu).
_FORA_SE_NAO_PEDIU = ("kit", "jogo", "par de", "usado", "usada",
                      "sucata", "recondicionado", "recondicionada",
                      "seminovo", "seminova")
_DOMINIOS_FORA = ("mercadolivre.com.br", "mercadolibre.com",
                  "youtube.com", "wikipedia.org", "facebook.com",
                  "instagram.com", "olx.com.br")


class PrecoNaoConfigurado(RuntimeError):
    """Chave do provedor ausente — recurso desligado, não é erro do usuário."""


class PrecoIndisponivel(RuntimeError):
    """Provedor fora do ar / limite do provedor / resposta inválida."""


class PrecoChaveRecusada(RuntimeError):
    """Chave existe mas o provedor recusou (401/403): erro de
    configuração que precisa aparecer, não silêncio de "desligado"."""


def _sem_acento(texto):
    return "".join(c for c in unicodedata.normalize("NFKD", texto or "")
                   if not unicodedata.combining(c)).lower()


# Placa antiga (ABC1234) e Mercosul (ABC1D23), com ou sem hífen.
# Placa NUNCA entra na busca nem na chave de cache: o cache é
# peça+modelo, compartilhado entre carros iguais de placas diferentes.
_PLACA_TOKEN_RE = re.compile(
    r"\b[A-Za-z]{3}-?\d[A-Za-z0-9]\d{2}\b")


def remover_placas(texto):
    return re.sub(r"\s+", " ", _PLACA_TOKEN_RE.sub(" ", texto or "")
                  ).strip(" -,")


def normalizar_consulta(q, veiculo=""):
    """Valida e monta a consulta peça+modelo, sem placa.

    ValueError se curta demais ou com URL/e-mail. Consulta longa é
    cortada na parte da peça, preservando o modelo no fim (cortar o
    fim perderia justamente o carro que a lupa deve respeitar).
    """
    consulta = remover_placas(q)
    veiculo = remover_placas(veiculo)
    if "://" in consulta or "@" in consulta \
            or "://" in veiculo or "@" in veiculo:
        raise ValueError("consulta inválida")
    if veiculo and _sem_acento(veiculo) not in _sem_acento(consulta):
        limite_peca = max(0, 120 - len(veiculo) - 1)
        if len(consulta) > limite_peca:
            consulta = consulta[:limite_peca].rsplit(" ", 1)[0]
        consulta = (consulta + " " + veiculo).strip()
    elif len(consulta) > 120:
        consulta = consulta[:120].rsplit(" ", 1)[0]
    if len(consulta) < 3:
        raise ValueError("consulta curta")
    return consulta


def chave_cache_preco(consulta):
    """Chave de cache peça+modelo normalizada (sem placa, sem acento).

    Caixa, acento, pontuação, ordem das palavras e palavras repetidas
    não mudam a chave: "Amortecedor Traseiro Prisma",
    "prisma amortecedor traseiro" e "AMORTECEDOR TRASEIRO PRISMA
    ABC1D23" são a mesma referência. Modelo/ano diferentes, não.
    """
    tokens = [t for t in re.findall(r"[a-z0-9]+",
                                    _sem_acento(remover_placas(consulta)))
              if t not in _STOP and (len(t) >= 2 or t.isdigit())]
    return " ".join(sorted(set(tokens)))


def preco_internet_configurado():
    """True se a chave do provedor escolhido existe no ambiente.

    A rota usa isto ANTES dos tetos: sem chave, a resposta é o 503
    "desligado" honesto sem queimar teto diário nem limite do usuário.
    """
    provedor = os.environ.get("PRICE_PROVIDER", "tavily").strip().lower()
    if provedor == "tavily":
        return bool(os.environ.get("TAVILY_API_KEY", "").strip())
    if provedor == "serper":
        return bool(os.environ.get("SERPER_API_KEY", "").strip())
    return False


def _tokens(consulta):
    return [t for t in re.findall(r"[a-z0-9]+", _sem_acento(consulta))
            if t not in _STOP and (len(t) >= 3 or t.isdigit())]


_RE_PRECO = re.compile(
    r"R\$\s*(\d{1,3}(?:\.\d{3})*,\d{2}|\d+,\d{2}|\d{1,3}(?:\.\d{3})+|\d+)")


def _para_float(bruto):
    bruto = bruto.strip()
    if "," in bruto:
        return float(bruto.replace(".", "").replace(",", "."))
    return float(bruto.replace(".", ""))


def extrair_precos_brl(texto):
    """Preços à vista literais do trecho. Parcela/frete/mensalidade fora.

    "de R$ 399,90 por R$ 299,90" -> só 299,90 (o preço de venda).
    "12x de R$ 29,90" -> nada (parcela não é preço da peça).
    """
    texto = texto or ""
    # de/por: descarta o "de" quando há "por" logo depois.
    texto = re.sub(r"[Dd]e\s+R\$\s*[\d.,]+\s+por\s+(R\$)",
                   r"por \1", texto)
    precos = []
    for m in _RE_PRECO.finditer(texto):
        antes = _sem_acento(texto[max(0, m.start() - 32):m.start()])
        # Só o trecho depois da última vírgula/ponto-e-vírgula conta:
        # "frete R$ 19,90, ou R$ 299,90" não pode derrubar o 299,90.
        antes = re.split(r"[,;|•\n]\s+", antes)[-1]
        depois = _sem_acento(texto[m.end():m.end() + 16])
        if re.search(r"\d+\s*x\s*(de\s*)?$", antes):
            continue                      # 12x de R$ ...
        if re.match(r"\s*x\s*\d+", depois):
            continue                      # R$ 29,90 x12 (parcela)
        if re.match(r"(,\d)?\s+mil\b", depois):
            continue                      # R$ 1,5 mil != R$ 1,50
        if "parcela" in antes or "frete" in antes or "envio" in antes:
            continue
        if any(p in antes for p in ("economi", "desconto", "cupom",
                                    "cashback", "codigo", "cod.")):
            continue                      # valor do desconto/código
        if depois.startswith("/mes") or "por mes" in depois \
                or "mensal" in depois:
            continue
        try:
            valor = _para_float(m.group(1))
        except ValueError:
            continue
        if PRECO_MIN <= valor <= PRECO_MAX:
            precos.append(round(valor, 2))
    return precos


def _relevante(consulta, titulo, texto, url):
    tokens = _tokens(consulta)
    if not tokens:
        return False
    alvo = _sem_acento(titulo + " " + texto + " " + url)
    # Pelo menos 1 termo no título/URL: trecho solto citando a peça
    # (ex.: "veja também") não transforma outro produto em referência.
    titulo_url = _sem_acento(titulo + " " + url)
    if not any(t in titulo_url for t in tokens):
        return False
    achados = sum(1 for t in tokens if t in alvo)
    # Ex.: "amortecedor traseiro prisma" exige >= 2 dos 3 termos.
    return achados >= max(1, -(-len(tokens) * 3 // 5))  # ceil(60%)


def _dominio(url):
    try:
        host = urlparse(url).netloc.lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _candidatos_validos(consulta, candidatos):
    """Filtra relevância/kit/usado/domínio e deduplica (máx. 2/domínio)."""
    pedido = _sem_acento(consulta)
    # Número grande da própria consulta (código da peça, ano) lido
    # como "R$ <número>" é código/ano, não preço: fora.
    codigos = {t for t in re.findall(r"\d+", pedido) if len(t) >= 4}
    vistos, por_dominio, validos = set(), {}, []
    for c in candidatos:
        titulo = (c.get("titulo") or "").strip()
        url = (c.get("url") or "").strip()
        preco = c.get("preco")
        if not titulo or not url.startswith("https://"):
            continue
        if not isinstance(preco, (int, float)) \
                or not (PRECO_MIN <= preco <= PRECO_MAX):
            continue
        if float(preco).is_integer() \
                and str(int(preco)) in codigos:
            continue
        dominio = _dominio(url)
        if not dominio or any(dominio == d or dominio.endswith("." + d)
                              for d in _DOMINIOS_FORA):
            continue
        titulo_norm = _sem_acento(titulo)
        if any(p in titulo_norm and p not in pedido
               for p in _FORA_SE_NAO_PEDIU):
            continue
        if not _relevante(consulta, titulo, c.get("texto") or "", url):
            continue
        chave = (dominio, round(float(preco), 2),
                 re.sub(r"[^a-z0-9]", "", titulo_norm)[:60])
        if chave in vistos or por_dominio.get(dominio, 0) >= 2:
            continue
        vistos.add(chave)
        por_dominio[dominio] = por_dominio.get(dominio, 0) + 1
        validos.append({
            "titulo": titulo[:160],
            "loja": (c.get("loja") or dominio)[:60],
            "dominio": dominio,
            "preco": round(float(preco), 2),
            "url": url,
            "fonte": "internet",
            # Data do anúncio só se o provedor mandar; nunca inventada.
            "publicado_em": c.get("publicado_em") or None,
        })
    return validos


def resumir(consulta, candidatos, provedor):
    """Média/min/max/mediana só com amostra suficiente; senão honesto."""
    amostras = _candidatos_validos(consulta, candidatos)
    base = {
        "consulta": consulta,
        "origem": "Internet (anúncios públicos via %s)" % provedor,
        "provedor": provedor,
        "consultado_em": datetime.now(timezone.utc).isoformat(),
        "aviso": ("Preço de anúncio na internet, sem frete; pode ser de "
                  "marca/versão diferente. Confira no link antes de "
                  "usar como base. Não é o seu custo."),
    }
    if len(amostras) >= MIN_AMOSTRAS:
        # Também com 3: uma isca de R$ 1 ao lado de R$ 300/R$ 350
        # cai fora e sobra amostra insuficiente -> sem média, honesto.
        mediana = statistics.median(a["preco"] for a in amostras)
        amostras = [a for a in amostras
                    if mediana / 4 <= a["preco"] <= mediana * 4]
    if len(amostras) < MIN_AMOSTRAS:
        return {**base, "encontrado": False, "count": len(amostras),
                "media": None, "min": None, "max": None,
                "mediana": None, "fontes": amostras}
    precos = [a["preco"] for a in amostras]
    return {**base, "encontrado": True, "count": len(amostras),
            "media": round(statistics.fmean(precos), 2),
            "min": min(precos), "max": max(precos),
            "mediana": round(statistics.median(precos), 2),
            "fontes": sorted(amostras, key=lambda a: a["preco"])[:10]}


def _post_json(url, headers, corpo, http_post):
    try:
        resp = http_post(url, headers=headers, json=corpo, timeout=15)
    except requests.RequestException:
        raise PrecoIndisponivel("sem resposta do provedor")
    if resp.status_code in (401, 403):
        raise PrecoChaveRecusada("chave recusada pelo provedor")
    if resp.status_code == 429:
        raise PrecoIndisponivel("limite do provedor atingido")
    if resp.status_code != 200:
        raise PrecoIndisponivel("provedor respondeu HTTP %s"
                                % resp.status_code)
    try:
        dados = resp.json()
    except Exception:
        raise PrecoIndisponivel("resposta inválida do provedor")
    if not isinstance(dados, dict):
        raise PrecoIndisponivel("resposta inválida do provedor")
    return dados


def _preco_do_trecho(precos):
    """Um preço por anúncio, ou None se o trecho é ambíguo.

    Trecho com preços muito divergentes (peça + outro produto,
    "veja também") não vira referência: melhor perder a fonte do
    que atribuir à peça o preço de outra coisa. Pix x cartão
    (diferença pequena) mantém o primeiro, que é o de venda.
    """
    if not precos:
        return None
    if max(precos) > min(precos) * 3:
        return None
    return precos[0]


def buscar_tavily(consulta, http_post=None):
    chave = os.environ.get("TAVILY_API_KEY", "").strip()
    if not chave:
        raise PrecoNaoConfigurado("TAVILY_API_KEY não configurada")
    dados = _post_json(
        TAVILY_URL,
        {"Authorization": "Bearer " + chave,
         "Content-Type": "application/json"},
        {"query": consulta + " preço comprar",
         "search_depth": "basic",          # 1 crédito (advanced = 2)
         "max_results": 20,
         "country": os.environ.get("TAVILY_COUNTRY", "brazil"),
         "exclude_domains": list(_DOMINIOS_FORA),
         "include_answer": False,          # resposta de IA nunca vira preço
         "include_raw_content": False},
        http_post or requests.post)
    candidatos = []
    resultados = dados.get("results")
    for r in resultados if isinstance(resultados, list) else []:
        if not isinstance(r, dict):
            continue
        preco = _preco_do_trecho(extrair_precos_brl(
            (r.get("title") or "") + " " + (r.get("content") or "")))
        if preco is not None:
            candidatos.append({"titulo": r.get("title"),
                               "url": r.get("url"),
                               "texto": r.get("content") or "",
                               "preco": preco,
                               "publicado_em":
                                   r.get("published_date") or None})
    return resumir(consulta, candidatos, "Tavily")


def buscar_serper(consulta, http_post=None):
    chave = os.environ.get("SERPER_API_KEY", "").strip()
    if not chave:
        raise PrecoNaoConfigurado("SERPER_API_KEY não configurada")
    dados = _post_json(
        SERPER_URL,
        {"X-API-KEY": chave, "Content-Type": "application/json"},
        {"q": consulta, "gl": "br", "hl": "pt-br", "num": 40},
        http_post or requests.post)
    candidatos = []
    itens = dados.get("shopping")
    for item in itens if isinstance(itens, list) else []:
        if not isinstance(item, dict):
            continue
        preco = _preco_do_trecho(
            extrair_precos_brl(item.get("price") or ""))
        if preco is not None:
            candidatos.append({"titulo": item.get("title"),
                               "url": item.get("link"),
                               "loja": item.get("source"),
                               "texto": item.get("title") or "",
                               "preco": preco})
    return resumir(consulta, candidatos, "Google Shopping via Serper")


def buscar_preco_internet(consulta, http_post=None):
    provedor = os.environ.get("PRICE_PROVIDER", "tavily").strip().lower()
    if provedor == "tavily":
        return buscar_tavily(consulta, http_post)
    if provedor == "serper":
        return buscar_serper(consulta, http_post)
    raise PrecoNaoConfigurado("PRICE_PROVIDER desconhecido: " + provedor)

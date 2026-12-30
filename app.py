# QUEM MAIS APROVA? - VERSÃO 1
# Mostra quais órgãos consultar, além da prefeitura, antes de prometer o prazo de um projeto.
# Não usa IA, não exige chaves e não grava nada em arquivo ou banco de dados.

import math
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html import escape
from urllib.parse import unquote, urljoin, urlparse

import requests
import streamlit as st
from fpdf import FPDF

st.set_page_config(page_title="Quem mais aprova?", page_icon="📍", layout="centered")

# ------------------------------------------------------------
# 1. CONFIGURAÇÕES
# ------------------------------------------------------------
PETROLEO = "#0F3D4C"
TINTA = "#0B2730"
LIMA = "#D8F04A"
GELO = "#EAF4F6"
AMARELO_CLARO = "#FFF0C2"
MINUTOS_RASCUNHO = 30

# Até que distância o app avisa, em metros.
# 2 km para área de conservação vem da Resolução CONAMA 428/2010, art. 5.
# Os outros são margens de busca do app: a lei não fixa um raio único para eles.
RAIO_IPHAN = 300
RAIO_AERODROMO = 20000
RAIO_CONSERVACAO = 2000
RAIO_RODOVIA = 100
RAIO_FERROVIA = 100

IDENTIFICACAO = {"User-Agent": "QuemMaisAprova/1.0 (consulta inicial para arquitetos)"}
IPHAN = "https://geoserver.iphan.gov.br/geoserver/ows"
DECEA = "https://geoaisweb.decea.mil.br/geoserver/wfs"
IBAMA = "https://pamgia.ibama.gov.br/server/rest/services/BasesSincronizadas/"
BUSCA_ENDERECO = "https://nominatim.openstreetmap.org/search"
ALTITUDE = "https://api.opentopodata.org/v1/srtm30m"


class SemResposta(Exception):
    """A fonte não respondeu ou respondeu algo que não dá para ler."""


# ------------------------------------------------------------
# 2. CONTAS NO MAPA
# ------------------------------------------------------------
def no_brasil(lat, lon):
    return -34 <= lat <= 6 and -74 <= lon <= -28


def em_metros(ponto, centro):
    """Transforma (longitude, latitude) em metros a partir do terreno."""
    lat, lon = centro
    return ((ponto[0] - lon) * 111320 * math.cos(math.radians(lat)), (ponto[1] - lat) * 110574)


def mais_perto_no_trecho(a, b):
    """Ponto do trecho a-b mais perto do terreno, que fica em (0, 0)."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    tamanho = dx * dx + dy * dy
    t = max(0, min(1, -(a[0] * dx + a[1] * dy) / tamanho)) if tamanho else 0
    return a[0] + t * dx, a[1] + t * dy


def medir_linhas(linhas, centro):
    melhor = None
    for linha in linhas:
        pontos = [em_metros(p, centro) for p in linha]
        for a, b in zip(pontos, pontos[1:] or pontos):
            x, y = mais_perto_no_trecho(a, b)
            if melhor is None or math.hypot(x, y) < melhor[0]:
                melhor = (math.hypot(x, y), x, y)
    return melhor


def terreno_dentro(aneis, centro):
    dentro = False
    for anel in aneis:
        pontos = [em_metros(p, centro) for p in anel]
        for (x1, y1), (x2, y2) in zip(pontos, pontos[1:] + pontos[:1]):
            if (y1 > 0) != (y2 > 0) and x1 - y1 * (x2 - x1) / (y2 - y1) > 0:
                dentro = not dentro
    return dentro


def medir(geometria, centro):
    """Devolve (distância, leste, norte) em metros, ou None se não houver desenho."""
    if not geometria:
        return None
    if "rings" in geometria:
        poligonos = [geometria["rings"]]
    elif "paths" in geometria:
        return medir_linhas(geometria["paths"], centro)
    else:
        tipo, pontos = geometria["type"], geometria["coordinates"]
        if tipo == "Point":
            return medir_linhas([[pontos]], centro)
        if tipo == "MultiPoint":
            return medir_linhas([[p] for p in pontos], centro)
        if tipo not in ("Polygon", "MultiPolygon"):
            return None
        poligonos = [pontos] if tipo == "Polygon" else pontos
    if any(terreno_dentro(aneis, centro) for aneis in poligonos):
        return 0.0, 0.0, 0.0
    return medir_linhas([anel for aneis in poligonos for anel in aneis], centro)


def direcao(x, y):
    nomes = ["ao norte", "a nordeste", "a leste", "a sudeste", "ao sul", "a sudoeste", "a oeste", "a noroeste"]
    return nomes[round(math.degrees(math.atan2(x, y)) / 45) % 8]


def distancia(metros):
    if metros < 1000:
        return f"{max(10, round(metros / 10) * 10)} m"
    return f"{metros / 1000:.1f} km".replace(".0", "").replace(".", ",")


def onde_esta(item):
    if item["metros"] < 1:
        return "sobre o terreno"
    return f"a {distancia(item['metros'])}, {direcao(item['x'], item['y'])}"


def caixa(centro, metros):
    lat, lon = centro
    dlat = metros / 110574
    dlon = metros / (111320 * math.cos(math.radians(lat)))
    return f"{lon - dlon:.5f},{lat - dlat:.5f},{lon + dlon:.5f},{lat + dlat:.5f}"


# ------------------------------------------------------------
# 3. CONSULTAS AOS MAPAS OFICIAIS
# ------------------------------------------------------------
def baixar(endereco, parametros):
    for tentativa in range(2):
        try:
            resposta = requests.get(endereco, params=parametros, headers=IDENTIFICACAO, timeout=14)
            resposta.raise_for_status()
            return resposta.json()
        except (requests.RequestException, ValueError) as erro:
            if tentativa:
                raise SemResposta from erro
            time.sleep(1)


def buscar_wfs(endereco, camada, centro, raio):
    dados = baixar(endereco, {
        "service": "WFS", "version": "1.0.0", "request": "GetFeature", "typeName": camada,
        "bbox": caixa(centro, raio), "maxFeatures": 200, "outputFormat": "application/json"})
    if "features" not in dados:
        raise SemResposta
    return [(f.get("properties") or {}, f.get("geometry")) for f in dados["features"]]


def buscar_ibama(camada, centro, raio):
    dados = baixar(f"{IBAMA}{camada}/MapServer/0/query", {
        "geometry": caixa(centro, raio), "geometryType": "esriGeometryEnvelope", "inSR": 4674,
        "outSR": 4674, "outFields": "*", "maxAllowableOffset": 0.00005, "f": "json"})
    if "features" not in dados:
        raise SemResposta
    return [({k.lower(): v for k, v in (f.get("attributes") or {}).items()}, f.get("geometry"))
            for f in dados["features"]]


def selecionar(lista, centro, raio, codigo, montar):
    """Mede cada item, tira os repetidos e devolve os mais próximos primeiro."""
    achados = {}
    for dados, geometria in lista:
        medida = medir(geometria, centro)
        if not medida or medida[0] > raio:
            continue
        item = montar(dados) | {"metros": medida[0], "x": medida[1], "y": medida[2]}
        chave = dados.get(codigo) or item["nome"]
        if chave not in achados or medida[0] < achados[chave]["metros"]:
            achados[chave] = item
    return sorted(achados.values(), key=lambda i: i["metros"])


def consultar_iphan(centro):
    lista = (buscar_wfs(IPHAN, "SICG:tg_bem_classificacao", centro, RAIO_IPHAN)
             + buscar_wfs(IPHAN, "SICG:bem_poligono", centro, RAIO_IPHAN))
    return selecionar(lista, centro, RAIO_IPHAN, "id_bem", lambda d: {
        "nome": (d.get("identificacao_bem") or "Bem sem nome no mapa").strip(),
        "tipo": d.get("ds_natureza") or "Bem cadastrado"})


def consultar_aerodromos(centro):
    lista = buscar_wfs(DECEA, "ICA:airport", centro, RAIO_AERODROMO)
    return selecionar(lista, centro, RAIO_AERODROMO, "localidade_id", lambda d: {
        "nome": " ".join(f"{d.get('nome') or 'Aeródromo'} ({d.get('localidade_id') or 'sem código'})".split()),
        "tipo": "Aeródromo"})


def consultar_conservacao(centro):
    lista = buscar_ibama("lim_unidades_conservação_mma_a", centro, RAIO_CONSERVACAO)
    achados = selecionar(lista, centro, RAIO_CONSERVACAO, "uc_id", lambda d: {
        "nome": d.get("nome_uc") or "Unidade de conservação",
        "tipo": d.get("categoria") or "", "gestor": d.get("org_gestor") or ""})
    # Fora dos limites, a regra dos 2 km não vale para APA nem para RPPN.
    isentas = ("área de proteção ambiental", "reserva particular do patrimônio natural")
    return [i for i in achados if i["metros"] < 1 or i["tipo"].strip().lower() not in isentas]


def consultar_rodovias(centro):
    lista = buscar_ibama("line_rodovias_federais_dnit_l", centro, RAIO_RODOVIA)
    return selecionar(lista, centro, RAIO_RODOVIA, "vl_br", lambda d: {
        "nome": f"BR-{d['vl_br']}" if d.get("vl_br") else "Rodovia federal", "tipo": "Rodovia federal"})


def consultar_ferrovias(centro):
    lista = buscar_ibama("line_ferrovias_federais_dnit_l", centro, RAIO_FERROVIA)
    return selecionar(lista, centro, RAIO_FERROVIA, "linha", lambda d: {
        "nome": d.get("linha") or "Ferrovia federal", "tipo": "Ferrovia federal"})


def consultar_altitude(centro):
    dados = baixar(ALTITUDE, {"locations": f"{centro[0]:.6f},{centro[1]:.6f}"})
    return round(dados["results"][0]["elevation"])


FONTES = {"iphan": consultar_iphan, "aero": consultar_aerodromos, "conservacao": consultar_conservacao,
          "rodovia": consultar_rodovias, "ferrovia": consultar_ferrovias, "altitude": consultar_altitude}


def consultar_tudo(centro, quais):
    """Faz as consultas ao mesmo tempo. None quer dizer: a fonte não respondeu."""
    def uma(nome):
        try:
            return FONTES[nome](centro)
        except (SemResposta, KeyError, TypeError, ValueError, IndexError, AttributeError):
            return None
    with ThreadPoolExecutor(max_workers=6) as equipe:
        return dict(zip(quais, equipe.map(uma, quais)))


# ------------------------------------------------------------
# 4. DO ENDEREÇO AO PONTO NO MAPA
# ------------------------------------------------------------
NUMERO = r"(-?\d{1,3}\.\d{3,})"


def ler_coordenadas(texto):
    """Entende -30.0331, -51.2300 e também 30°01'59.2\"S 51°13'48.0\"W."""
    graus = re.findall(r"(\d{1,2})\s*°\s*(\d{1,2})\s*['’′]\s*([\d.,]+)\s*[\"”″]?\s*([NSLOEW])", texto, re.I)
    if len(graus) == 2:
        valores = [(int(g) + int(m) / 60 + float(s.replace(",", ".").strip(".")) / 3600)
                   * (-1 if letra.upper() in "SOW" else 1) for g, m, s, letra in graus]
    else:
        par = re.fullmatch(rf"\s*\(?{NUMERO}\s*[,;\s]\s*{NUMERO}\)?\s*", texto)
        if not par:
            return None
        valores = [float(par[1]), float(par[2])]
    return tuple(valores) if no_brasil(*valores) else None


def endereco_do_google(url):
    partes = urlparse(url)
    site = (partes.hostname or "").lower()
    return partes.scheme == "https" and (
        site in ("maps.app.goo.gl", "goo.gl", "g.co")
        or re.fullmatch(r"(www\.|maps\.|consent\.)?google\.com(\.br)?", site) is not None)


def ler_link(url):
    """Acha o ponto dentro de um link do Google Maps, seguindo os links curtos."""
    for _ in range(6):
        if not endereco_do_google(url):
            return None
        limpo_ = unquote(unquote(url)).replace("+", " ")
        for modelo in (rf"!3d{NUMERO}!4d{NUMERO}", rf"[?&](?:q|query|ll|destination)={NUMERO}\s*,\s*{NUMERO}",
                       rf"/search/{NUMERO}\s*,\s*{NUMERO}", rf"@{NUMERO},{NUMERO}"):
            par = re.search(modelo, limpo_)
            if par and no_brasil(float(par[1]), float(par[2])):
                return float(par[1]), float(par[2])
        try:
            resposta = requests.get(url, headers=IDENTIFICACAO, timeout=10, allow_redirects=False, stream=True)
            resposta.close()
        except requests.RequestException:
            return None
        if "Location" not in resposta.headers:
            return None
        url = urljoin(url, resposta.headers["Location"])
    return None


@st.cache_resource
def fila_de_enderecos():
    """O serviço gratuito aceita uma busca por segundo."""
    return {"trava": threading.Lock(), "ultima": 0.0}


@st.cache_data(ttl=86400, max_entries=500, show_spinner=False)
def buscar_endereco(texto):
    fila = fila_de_enderecos()
    with fila["trava"]:
        time.sleep(max(0, 1.1 - (time.time() - fila["ultima"])))
        try:
            dados = baixar(BUSCA_ENDERECO, {"q": texto, "format": "jsonv2", "countrycodes": "br",
                                            "limit": 4, "accept-language": "pt-BR"})
        finally:
            fila["ultima"] = time.time()
    try:
        return [{"nome": d["display_name"], "lat": float(d["lat"]), "lon": float(d["lon"])} for d in dados]
    except (KeyError, TypeError, ValueError) as erro:
        raise SemResposta from erro


def procurar(texto):
    """Devolve (lista de pontos, mensagem de erro)."""
    ajuda = "Abra o Google Maps, segure o dedo sobre o terreno, copie os números que aparecem e cole aqui."
    ponto = ler_coordenadas(texto)
    link = re.search(r"https://\S+", texto)
    if not ponto and link:
        ponto = ler_link(link[0])
        if not ponto:
            return [], "Não consegui ler esse link. " + ajuda
    if ponto:
        return [{"nome": f"Ponto {ponto[0]:.5f}, {ponto[1]:.5f}", "lat": ponto[0], "lon": ponto[1]}], ""
    try:
        achados = buscar_endereco(" ".join(texto.split()))
    except SemResposta:
        return [], "A busca de endereços não respondeu agora. " + ajuda
    if not achados:
        return [], "Não achei esse endereço. Confira a rua e a cidade. Outra saída: " + ajuda[0].lower() + ajuda[1:]
    return achados, ""


# ------------------------------------------------------------
# 5. MEMÓRIA DO APP
# ------------------------------------------------------------
def dados_vazios():
    return {"texto": "", "pontos": [], "escolha": 0, "altura": "", "resultado": {}, "dias": "60", "quando": ""}


@st.cache_resource
def rascunhos():
    """Guarda as respostas por pouco tempo, caso o celular recarregue a página."""
    return {}


def guardar_rascunho():
    codigo = st.session_state.get("rascunho")
    if not codigo:
        codigo = secrets.token_urlsafe(16)
        st.session_state.rascunho = codigo
        limpeza = threading.Timer(MINUTOS_RASCUNHO * 60, rascunhos().pop, args=(codigo, None))
        limpeza.daemon = True
        limpeza.start()
        st.session_state.rascunho_ate = time.time() + MINUTOS_RASCUNHO * 60
    if time.time() < st.session_state.rascunho_ate:
        rascunhos()[codigo] = {"etapa": st.session_state.etapa, "dados": st.session_state.dados,
                               "ate": st.session_state.rascunho_ate}
        st.query_params["r"] = codigo


def apagar_rascunho():
    rascunhos().pop(st.session_state.pop("rascunho", None), None)
    if "r" in st.query_params:
        del st.query_params["r"]


def iniciar_memoria():
    if "etapa" in st.session_state:
        return
    st.session_state.etapa = "inicio"
    st.session_state.dados = dados_vazios()
    st.session_state.contador = 0
    codigo = st.query_params.get("r")
    salvo = rascunhos().get(codigo) if codigo else None
    if salvo:
        st.session_state.etapa = salvo["etapa"]
        st.session_state.dados = salvo["dados"]
        st.session_state.rascunho = codigo
        st.session_state.rascunho_ate = salvo["ate"]
    elif codigo:
        del st.query_params["r"]


def campo(rotulo, nome, **opcoes):
    """Caixa de texto que começa com o que já foi salvo e não perde o que está sendo digitado."""
    chave = f"{nome}_{st.session_state.contador}"
    st.session_state.setdefault(chave, st.session_state.dados[nome])
    return st.text_input(rotulo, key=chave, **opcoes)


def ir_para(etapa):
    st.session_state.etapa = etapa
    st.session_state.contador += 1
    if etapa == "inicio":
        apagar_rascunho()
    st.rerun()


# ------------------------------------------------------------
# 6. TEXTOS
# ------------------------------------------------------------
def ler_numero(texto):
    texto = re.sub(r"\s*(m|metros|dias)\s*$", "", (texto or "").strip().lower()).replace(",", ".")
    return float(texto) if re.fullmatch(r"\d{1,4}(\.\d{1,2})?", texto) else None


def numero(valor):
    return f"{valor:.2f}".rstrip("0").rstrip(".").replace(".", ",")


def maiuscula(texto):
    return texto[:1].upper() + texto[1:]


def terreno():
    d = st.session_state.dados
    return d["pontos"][d["escolha"]]


def resumo_dos_itens(itens, raio):
    primeiro = f"{itens[0]['nome']}, {onde_esta(itens[0])}"
    if len(itens) == 1:
        return primeiro + "."
    return f"{len(itens)} registros a até {distancia(raio)}. O mais perto: {primeiro}."


def orgaos():
    """Monta a lista de quem consultar, com o motivo e o pedido pronto."""
    d, p = st.session_state.dados, terreno()
    r, altura = d["resultado"], numero(ler_numero(d["altura"]))
    local = f"Terreno: {p['nome']}\nLatitude: {p['lat']:.6f}\nLongitude: {p['lon']:.6f}"
    lista = []
    if r.get("iphan"):
        itens = r["iphan"]
        arqueologia = all("Arqueol" in i["tipo"] for i in itens)
        assunto = "sítio arqueológico cadastrado" if arqueologia else "bem cadastrado pelo IPHAN"
        lugar = "Há registro sobre o terreno" if itens[0]["metros"] < 1 else "O terreno fica perto"
        lista.append({
            "nome": "IPHAN", "motivo": resumo_dos_itens(itens, RAIO_IPHAN), "itens": itens,
            "prazo": "O IPHAN responde a uma consulta em até 30 dias. A análise para autorizar o projeto leva "
                     "até 45 dias, ou 60 em restauração. Os prazos podem ser prorrogados (Portaria 289/2025).",
            "site": "www.gov.br/iphan",
            "pedido": f"{local}\nAltura prevista: {altura} m\n\n{lugar} de {assunto}: "
                      f"{itens[0]['nome']}. Peço que informem se ele está em área protegida ou de entorno "
                      "de bem tombado, se o projeto precisa de autorização do IPHAN e quais critérios devo seguir."})
    aero = r.get("aero")
    if aero:
        motivo = resumo_dos_itens(aero, RAIO_AERODROMO).replace("registros", "aeródromos")
    elif aero is None:
        motivo = "O mapa de aeródromos não respondeu, mas a norma pede a pré-análise."
    else:
        motivo = f"Nenhum aeródromo no mapa a até {distancia(RAIO_AERODROMO)}, mas a norma pede a pré-análise."
    altitude = r.get("altitude")
    base = f"cerca de {altitude} m (estimativa por satélite)" if altitude is not None else "não encontrada"
    topo = f"\nAltitude do topo: cerca de {numero(altitude + ler_numero(d['altura']))} m" if altitude is not None else ""
    lista.append({
        "nome": "Aeronáutica", "motivo": motivo, "itens": aero or [],
        "prazo": "Comece pela pré-análise on-line. Ela mostra se o projeto precisa de autorização "
                 "(ICA 11-408). Confirme a altitude com o topógrafo antes de enviar.",
        "site": "aga.decea.mil.br",
        "pedido": f"{local}\nAltitude do terreno: {base}\nAltura do objeto: {altura} m{topo}"})
    if r.get("conservacao"):
        itens = r["conservacao"]
        gestor = f"\nÓrgão gestor: {itens[0]['gestor']}" if itens[0]["gestor"] else ""
        regra = ("O terreno está dentro da área." if itens[0]["metros"] < 1 else
                 "A regra dos 2 km vale para projetos com licenciamento ambiental e não se aplica a área "
                 "urbana consolidada (Resolução CONAMA 428/2010).")
        lista.append({
            "nome": "órgão ambiental", "motivo": resumo_dos_itens(itens, RAIO_CONSERVACAO), "itens": itens,
            "prazo": regra, "site": "cnuc.mma.gov.br",
            "pedido": f"{local}\nUnidade de conservação: {itens[0]['nome']}{gestor}\n\nPeço que informem se o "
                      "terreno está na unidade ou na zona de amortecimento e se o projeto precisa de licenciamento "
                      "ou de manifestação do gestor."})
    for chave, nome, quem in (("rodovia", "Rodovia federal", "DNIT ou concessionária da rodovia"),
                              ("ferrovia", "Ferrovia federal", "DNIT ou concessionária da ferrovia")):
        if r.get(chave):
            itens = r[chave]
            reducao = " Lei municipal pode reduzir para até 5 m." if chave == "rodovia" else ""
            lista.append({
                "nome": quem, "motivo": f"{nome}: {itens[0]['nome']}, {onde_esta(itens[0])}, medida pelo eixo.",
                "itens": itens, "site": "www.gov.br/dnit",
                "prazo": f"Além da faixa de domínio, a lei reserva 15 m de cada lado sem construção.{reducao} "
                         "(Lei 6.766/1979, art. 4)",
                "pedido": f"{local}\n{nome}: {itens[0]['nome']}\n\nPeço que informem a largura da faixa de domínio "
                          "neste trecho, o limite da faixa sem construção e se o acesso ao terreno precisa de autorização."})
    return lista


ROTULOS = {"iphan": "patrimônio cadastrado pelo IPHAN", "conservacao": "área de conservação",
           "rodovia": "rodovia federal", "ferrovia": "ferrovia federal"}


def juntar(lista):
    return lista[0] if len(lista) == 1 else ", ".join(lista[:-1]) + " e " + lista[-1]


def sem_achados():
    return [n for c, n in ROTULOS.items() if st.session_state.dados["resultado"].get(c) == []]


def sem_resposta():
    r = st.session_state.dados["resultado"]
    nomes = ROTULOS | {"aero": "aeródromos", "altitude": "altitude do terreno"}
    return {c: n for c, n in nomes.items() if r.get(c) is None}


def texto_da_proposta():
    nomes = ["a prefeitura"] + [f"{'a ' if o['nome'] == 'Aeronáutica' else 'o '}{o['nome']}" for o in orgaos()]
    dias = numero(ler_numero(st.session_state.dados["dias"]))
    return (f"O escritório entrega o projeto em {dias} dias úteis. Esse prazo não inclui o tempo de resposta "
            f"dos órgãos a consultar: {juntar(nomes)}. Exigências feitas por eles podem alterar o projeto, "
            "e o novo prazo será combinado com o cliente. Outros órgãos podem ser identificados ao longo do trabalho.")


LIMITES = ("Consulta inicial, feita em mapas federais que podem estar incompletos. Não inclui bens protegidos só "
           "pelo estado ou pela cidade, rios e margens, helipontos, zoneamento nem regras locais. Não substitui a "
           "resposta oficial dos órgãos nem a revisão do contrato.")
CREDITOS = ("Fontes: IPHAN, DECEA, IBAMA (dados do MMA e do DNIT), Open Topo Data (SRTM) e "
            "endereços © colaboradores do OpenStreetMap (openstreetmap.org/copyright).")


# ------------------------------------------------------------
# 7. PDF
# ------------------------------------------------------------
def limpar(texto):
    """Troca símbolos que a letra do PDF não conhece."""
    trocas = {"“": '"', "”": '"', "‘": "'", "’": "'", "–": "-", "—": "-", "…": "...", "•": "-", "\u00a0": " "}
    for de, para in trocas.items():
        texto = texto.replace(de, para)
    return texto.encode("latin-1", "ignore").decode("latin-1")


def desenhar_croqui(pdf, lista):
    """Mostra a direção de cada item. Não é um mapa em escala."""
    topo = pdf.get_y()
    cx, cy = 105, topo + 36
    pdf.set_fill_color(234, 244, 246)
    pdf.rect(22, topo, 166, 72, "F")
    pdf.set_draw_color(150, 180, 188)
    pdf.ellipse(cx - 26, cy - 26, 52, 52)
    pdf.set_font("Helvetica", "B", 9)
    pdf.text(cx - 1.2, topo + 6, "N")
    pdf.set_fill_color(15, 61, 76)
    pdf.rect(cx - 2.5, cy - 2.5, 5, 5, "F")
    pdf.set_font("Helvetica", "", 9)
    pdf.text(cx - 6, cy + 7.5, "Terreno")
    for n, orgao in enumerate(lista, 1):
        if not orgao["itens"] or orgao["itens"][0]["metros"] < 1:
            continue
        item = orgao["itens"][0]
        x = cx + 26 * item["x"] / item["metros"]
        y = cy - 26 * item["y"] / item["metros"]
        pdf.set_draw_color(15, 61, 76)
        pdf.line(cx, cy, x, y)
        pdf.set_fill_color(216, 240, 74)
        pdf.ellipse(x - 3.5, y - 3.5, 7, 7, "FD")
        pdf.set_font("Helvetica", "B", 10)
        pdf.text(x - 1, y + 1.3, str(n))
        pdf.set_font("Helvetica", "", 9)
        rotulo = distancia(item["metros"])
        pdf.text(x + 5 if x >= cx else x - 5 - pdf.get_string_width(rotulo), y + 1.3, rotulo)
    pdf.set_y(topo + 75)


def criar_pdf():
    d, p, lista = st.session_state.dados, terreno(), orgaos()
    pdf = FPDF(format="A4")
    pdf.set_margins(22, 20, 22)
    pdf.set_auto_page_break(True, margin=18)
    pdf.set_title("Consulta inicial de órgãos")
    pdf.add_page()

    def escrever(texto, tamanho=11, negrito=False, altura=5.6, depois=3):
        pdf.set_font("Helvetica", "B" if negrito else "", tamanho)
        pdf.multi_cell(0, altura, limpar(texto), align="L", new_x="LMARGIN", new_y="NEXT")
        pdf.ln(depois)

    escrever("Órgãos a consultar além da prefeitura", 17, True, 8, 3)
    escrever(f"Terreno: {p['nome']}\nCoordenadas: {p['lat']:.6f}, {p['lon']:.6f}\n"
             f"Altura prevista: {numero(ler_numero(d['altura']))} m\nConsulta feita em {d['quando']}", depois=4)
    desenhar_croqui(pdf, lista)
    escrever("Desenho fora de escala. Mostra a direção do item mais perto de cada órgão.", 9, depois=5)
    for n, orgao in enumerate(lista, 1):
        if pdf.will_page_break(45):
            pdf.add_page()
        escrever(f"{n}. {maiuscula(orgao['nome'])}", 13, True, depois=1)
        escrever(orgao["motivo"], depois=1)
        escrever(orgao["prazo"], depois=1)
        escrever(f"Site: {orgao['site']}", depois=2)
        for item in orgao["itens"][1:6]:
            escrever(f"- Também: {item['nome']}, {onde_esta(item)}", 10, altura=5, depois=0)
        pdf.ln(3)
    if pdf.will_page_break(50):
        pdf.add_page()
    if sem_achados():
        escrever(f"Nada encontrado nos mapas consultados: {juntar(sem_achados())}.")
    if sem_resposta():
        escrever(f"ATENÇÃO: não foi possível consultar {juntar(list(sem_resposta().values()))}. Verifique por fora.", negrito=True)
    escrever("Texto para a proposta", 13, True, depois=1)
    escrever(texto_da_proposta(), depois=5)
    escrever("Limites desta consulta", 13, True, depois=1)
    escrever(LIMITES, depois=2)
    escrever(f"Distâncias de busca: IPHAN {distancia(RAIO_IPHAN)}, aeródromos {distancia(RAIO_AERODROMO)}, área de "
             f"conservação {distancia(RAIO_CONSERVACAO)}, rodovias e ferrovias {distancia(RAIO_RODOVIA)} do eixo.", depois=2)
    escrever(CREDITOS, 9, altura=4.6)
    return bytes(pdf.output())


# ------------------------------------------------------------
# 8. APARÊNCIA
# ------------------------------------------------------------
def aplicar_visual():
    escura = st.session_state.etapa == "inicio"
    fundo = PETROLEO if escura else "#FFFFFF"
    letra = "#FFFFFF" if escura else TINTA
    st.markdown(f"""<style>
@import url('https://fonts.googleapis.com/css2?family=Archivo:wght@400;500;600;700;800&display=swap');
:root {{ color-scheme: light; }}
.stApp {{ background: {fundo} !important; color: {letra} !important; }}
.stApp p, .stApp label, .stApp input, .stApp button, .bloco {{ font-family: Archivo, sans-serif !important; }}
header[data-testid="stHeader"] {{ background: transparent !important; }}
header[data-testid="stHeader"], header[data-testid="stHeader"] * {{ pointer-events: none !important; }}
header[data-testid="stHeader"] button, header[data-testid="stHeader"] button * {{ pointer-events: auto !important; }}
[data-testid="stMainBlockContainer"] {{ max-width: 480px; padding: 3.2rem 1.4rem 3rem; }}
[data-testid="stHeaderActionElements"], [data-testid="InputInstructions"] {{ display: none !important; }}
[data-testid="stForm"] {{ border: 0 !important; padding: 0 !important; }}
/* Campos */
[data-testid="stWidgetLabel"] p {{ color: {letra} !important; font-size: 1.05rem !important; font-weight: 600 !important; }}
.stApp input {{
    font-size: 17px !important; color: {TINTA} !important; min-height: 50px;
    -webkit-text-fill-color: {TINTA} !important; background: #FFFFFF !important;
}}
.stApp input::placeholder {{ color: #52707A !important; -webkit-text-fill-color: #52707A !important; }}
.stApp [data-testid="stTextInputRootElement"], .stApp [data-baseweb="input"], .stApp [data-baseweb="base-input"] {{ background: #FFFFFF !important; border-color: #5B7882 !important; }}
[data-testid="stAlert"] > div {{ background: #FCE4E0 !important; }}
[data-testid="stAlert"] p {{ color: #7A1C0E !important; }}
[data-testid="stSpinner"] p {{ color: {TINTA} !important; }}
/* Opções em cartões */
[role="radiogroup"] {{ gap: 8px !important; width: 100%; }}
[data-testid="stElementContainer"]:has([data-testid="stRadio"]), [data-testid="stRadio"], [data-testid="stRadio"] > div,
[role="radiogroup"] > div {{ width: 100% !important; }}
[role="radiogroup"] label {{
    width: 100%; margin: 0 !important; padding: 10px 14px !important; min-height: 48px;
    border: 2px solid #C4D6DB; border-radius: 10px; align-items: center; background: #FFFFFF;
}}
[role="radiogroup"] label:has(input:checked) {{ border-color: {PETROLEO}; background: {GELO}; }}
[role="radiogroup"] label p {{ color: {TINTA} !important; font-size: 0.98rem; line-height: 1.35; }}
[role="radiogroup"] label div:has(+ [data-testid="stMarkdownContainer"]) {{ display: none !important; }}
/* Botões */
div.stButton, div.stDownloadButton, [data-testid="stFormSubmitButton"], [data-testid="stElementContainer"]:has(div.stButton),
[data-testid="stElementContainer"]:has(div.stDownloadButton),
[data-testid="stElementContainer"]:has([data-testid="stFormSubmitButton"]) {{ width: 100% !important; }}
div.stButton button, div.stDownloadButton button, [data-testid="stFormSubmitButton"] button {{
    width: 100% !important; min-height: 54px; border-radius: 10px !important;
    background: transparent !important; border: 2px solid {letra} !important;
}}
div.stButton button p, div.stDownloadButton button p, [data-testid="stFormSubmitButton"] button p {{
    font-size: 1.1rem !important; font-weight: 700 !important; color: {letra} !important;
}}
.stApp div button[data-testid="stBaseButton-primary"], .stApp div button[data-testid="stBaseButton-primaryFormSubmit"] {{
    background: {LIMA} !important; border-color: {LIMA} !important;
}}
.stApp div button[data-testid="stBaseButton-primary"] p, .stApp div button[data-testid="stBaseButton-primaryFormSubmit"] p {{
    color: {TINTA} !important;
}}
/* Pedido que abre e fecha */
[data-testid="stExpander"] details {{ border: 2px solid {PETROLEO} !important; border-radius: 10px !important; background: #FFFFFF !important; }}
[data-testid="stExpander"] summary {{ min-height: 48px; color: {TINTA} !important; background: #FFFFFF !important; border-radius: 10px; }}
[data-testid="stExpander"] summary p {{ font-size: 1.02rem !important; font-weight: 700 !important; color: {TINTA} !important; }}
[data-testid="stExpander"] summary svg, [data-testid="stExpander"] summary span {{ color: {TINTA} !important; fill: {TINTA}; }}
/* Peças do app */
[data-testid="stMarkdownContainer"]:has(> .bloco) {{ margin-bottom: 0 !important; }}
.bloco {{ overflow-wrap: anywhere; }}
.titulo {{ font-size: 1.75rem; line-height: 1.12; font-weight: 800; margin: 4px 0 6px; }}
.titulo.grande {{ font-size: 2.2rem; line-height: 1.08; }}
.texto {{ font-size: 1.1rem; line-height: 1.45; }}
.miudo {{ font-size: 0.92rem; line-height: 1.42; color: {'#D5E8ED' if escura else '#3F5A63'}; }}
.barra {{ display: flex; gap: 6px; }}
.barra div {{ flex: 1; height: 6px; background: #DCE7EA; }}
.barra .feita {{ background: {PETROLEO}; }}
.orgao {{ line-height: 1.4; margin-top: 8px; }}
.orgao b {{ display: block; font-size: 1.25rem; font-weight: 800; line-height: 1.25; }}
.pedido {{ background: {GELO}; color: {TINTA}; border-radius: 8px; padding: 12px 14px; line-height: 1.45; white-space: pre-line; }}
.aviso {{ background: {AMARELO_CLARO}; color: {TINTA}; border-radius: 10px; padding: 12px 14px; line-height: 1.4; }}
.sub {{ font-size: 1.1rem; font-weight: 700; margin: 8px 0 0; }}
</style>""", unsafe_allow_html=True)


def limpo(texto):
    """Mostra o texto como ele é, sem virar código nem formatação."""
    seguro = escape(str(texto))
    for sinal in "\\`*_[]$~:|":
        seguro = seguro.replace(sinal, f"&#{ord(sinal)};")
    return seguro.replace("\n", "<br>")


def bloco(classe, conteudo):
    st.markdown(f'<div class="bloco {classe}">{conteudo}</div>', unsafe_allow_html=True)


def barra(feitas):
    bloco("barra", "".join(f'<div class="{"feita" if n < feitas else ""}"></div>' for n in range(3)))


@st.cache_resource
def peca_copiar():
    return st.components.v2.component(
        "copiar_pedido",
        html="""<button type="button"></button>""",
        css=f"""button {{ width: 100%; min-height: 50px; border-radius: 10px; border: 0; background: {PETROLEO};
                color: #FFFFFF; font: 700 17px Archivo, sans-serif; }}""",
        js="""
        export default function (peca) {
            const botao = peca.parentElement.querySelector("button");
            const { texto, rotulo } = peca.data;
            botao.textContent = rotulo;
            botao.onclick = async () => {
                let copiou = true;
                try {
                    await navigator.clipboard.writeText(texto);
                } catch (erro) {
                    const caixa = document.createElement("textarea");
                    caixa.value = texto;
                    caixa.style.position = "fixed";
                    caixa.style.opacity = "0";
                    document.body.appendChild(caixa);
                    caixa.select();
                    copiou = document.execCommand("copy");
                    caixa.remove();
                }
                botao.textContent = copiou ? "Copiado!" : "Não deu para copiar";
                setTimeout(() => { botao.textContent = rotulo; }, 2500);
            };
        }
        """)


def botao_copiar(texto, rotulo, chave):
    peca_copiar()(key=chave, data={"texto": texto, "rotulo": rotulo})


def ajudante_da_tela():
    """Abre cada etapa no topo e protege a digitação se a internet oscilar."""
    codigo = f"""<script>
        const pagina = window.parent.document;
        if (pagina.body.dataset.tela !== "{st.session_state.contador}") {{
            pagina.body.dataset.tela = "{st.session_state.contador}";
            [pagina.querySelector('[data-testid="stMain"]'), pagina.documentElement, pagina.body]
                .forEach((alvo) => {{ if (alvo) alvo.scrollTop = 0; }});
        }}
        const teclado = () => pagina.querySelectorAll('input[aria-label*="em metros"], input[aria-label*="em dias"]')
            .forEach((c) => {{ c.inputMode = "decimal"; }});
        teclado();
        new MutationObserver((mudancas) => {{
            mudancas.forEach((m) => {{
                if (m.type === "attributes" && m.target.matches("input") && m.target.disabled)
                    m.target.disabled = false;
            }});
            teclado();
        }}).observe(pagina.body, {{ subtree: true, childList: true, attributes: true, attributeFilter: ["disabled"] }});
        </script>"""
    if hasattr(st, "iframe"):
        st.iframe(codigo, height=1)
    else:
        import streamlit.components.v1 as componentes
        componentes.html(codigo, height=1)


# ------------------------------------------------------------
# 9. TELAS
# ------------------------------------------------------------
DESENHO = """<svg viewBox="0 0 342 230" width="100%" role="img" aria-label="Terreno no mapa, perto de um prédio histórico, uma pista de pouso e uma mata">
<path d="M0 78 H342 M0 156 H342 M112 0 V230 M230 0 V230" stroke="#2C6070" stroke-width="10"/><rect x="122" y="88" width="98" height="58" fill="#D8F04A"/>
<path d="M100 48 L140 78 M244 184 L206 128 M88 190 L134 132" stroke="#D8F04A" stroke-width="3" stroke-dasharray="5 6" fill="none"/>
<path d="M171 62 C155 62 146 73 146 86 C146 102 171 124 171 124 C171 124 196 102 196 86 C196 73 187 62 171 62 Z" fill="#FFFFFF"/><circle cx="171" cy="86" r="9" fill="#0F3D4C"/>
<path d="M20 60 H92 V66 H20 Z M24 30 L56 12 L88 30 Z M28 34 H36 V56 H28 Z M52 34 H60 V56 H52 Z M76 34 H84 V56 H76 Z" fill="#A9D3DE"/>
<path d="M250 180 L330 206 L326 218 L246 192 Z" fill="#A9D3DE"/><path d="M262 188 L276 193 M286 196 L300 201 M308 203 L318 206" stroke="#0F3D4C" stroke-width="3"/>
<path d="M26 214 L42 176 L58 214 Z M52 214 L70 168 L88 214 Z" fill="#A9D3DE"/></svg>"""


def tela_inicio():
    bloco("", DESENHO.replace("\n", ""))
    bloco("titulo grande", "Quem mais precisa aprovar este projeto?")
    bloco("texto", "Descubra antes de prometer o prazo ao cliente. O app cruza o terreno com mapas "
                   "oficiais e mostra quem consultar além da prefeitura.")
    if st.button("Consultar um terreno", type="primary"):
        ir_para("terreno")
    bloco("miudo", "Sem cadastro. O endereço é enviado só aos serviços de mapa, para fazer a consulta. "
                   f"O rascunho some em até {MINUTOS_RASCUNHO} minutos.")


def tela_terreno():
    d = st.session_state.dados
    barra(1)
    bloco("titulo", "Onde fica o terreno?")
    with st.form("form_endereco", enter_to_submit=True):
        texto = campo("Endereço ou localização do Google Maps", "texto", max_chars=600,
                      placeholder="Rua, número e cidade")
        buscar = st.form_submit_button("Procurar de novo" if d["pontos"] else "Procurar no mapa",
                                       type="secondary" if d["pontos"] else "primary")
    if buscar:
        d.update(texto=texto.strip(), pontos=[], escolha=0, resultado={})
        if len(d["texto"]) < 5:
            st.error("Digite a rua, o número e a cidade.")
        else:
            with st.spinner("Procurando..."):
                d["pontos"], erro = procurar(d["texto"])
            if erro:
                st.error(erro)
            else:
                st.rerun()
    if d["pontos"]:
        if len(d["pontos"]) > 1:
            escolha = st.radio("Qual destes?", range(len(d["pontos"])), index=d["escolha"], key=f"escolha_{hash(d['texto'])}_{st.session_state.contador}",
                               format_func=lambda n: re.sub(r"([\\`*_\[\]$~:|])", r"\\\1", d["pontos"][n]["nome"]))
            if escolha != d["escolha"]:
                d.update(escolha=escolha, resultado={})
        p = terreno()
        st.map({"lat": [p["lat"]], "lon": [p["lon"]]}, latitude="lat", longitude="lon",
               size=9, color="#E4482D", zoom=16, height=260)
        if len(d["pontos"]) == 1:
            bloco("texto", limpo(p["nome"]))
        bloco("miudo", "Confira se o ponto caiu no lugar certo. Se não, abra o Google Maps, segure o dedo sobre "
                       "o terreno, copie os números que aparecem e cole no campo acima. Endereços © colaboradores "
                       "do OpenStreetMap.")
        with st.form("form_altura", enter_to_submit=False):
            altura = campo("Altura prevista, em metros", "altura", max_chars=8, placeholder="Ex.: 15")
            seguir = st.form_submit_button("É aqui, consultar", type="primary")
        if seguir:
            d["altura"] = altura.strip()
            if not ler_numero(altura):
                st.error("Digite a altura do prédio em metros. Exemplo: 15")
            else:
                with st.spinner("Consultando os mapas oficiais. Pode levar meio minuto..."):
                    d["resultado"] = consultar_tudo((p["lat"], p["lon"]), list(FONTES))
                d["quando"] = datetime.now(timezone(timedelta(hours=-3))).strftime("%d/%m/%Y, às %H:%M")
                ir_para("orgaos")
    if st.button("Voltar"):
        ir_para("inicio")


def tela_orgaos():
    d = st.session_state.dados
    lista = orgaos()
    barra(2)
    bloco("titulo", f"Consulte {len(lista)} órgão{'s' if len(lista) > 1 else ''} além da prefeitura")
    falhas = sem_resposta()
    if falhas:
        bloco("aviso", f"<b>Consulta incompleta.</b> Não consegui verificar: {limpo(juntar(list(falhas.values())))}. "
                       "Isso não quer dizer que não haja nada lá.")
        if st.button("Tentar de novo"):
            p = terreno()
            with st.spinner("Consultando de novo..."):
                d["resultado"].update(consultar_tudo((p["lat"], p["lon"]), list(falhas)))
            st.rerun()
    for n, orgao in enumerate(lista):
        bloco("orgao", f"<b>{limpo(maiuscula(orgao['nome']))}</b>{limpo(orgao['motivo'])}")
        with st.expander("Ver pedido pronto"):
            bloco("", limpo(orgao["prazo"]))
            bloco("pedido", limpo(orgao["pedido"]))
            botao_copiar(orgao["pedido"], "Copiar pedido", f"copiar_{n}")
    if sem_achados():
        bloco("sub", "Nada encontrado nestes mapas")
        bloco("", limpo(maiuscula(juntar(sem_achados()))) + ".")
    bloco("aviso", "<b>O app não enxerga tudo.</b> Confira também o que é protegido pelo estado e pela cidade, "
                   "os rios e o zoneamento.")
    if st.button("Levar para a proposta", type="primary"):
        ir_para("proposta")
    if st.button("Voltar"):
        ir_para("terreno")


def tela_proposta():
    d = st.session_state.dados
    barra(3)
    bloco("titulo", "Separe o seu prazo do prazo deles")
    with st.form("form_prazo", enter_to_submit=True):
        dias = campo("Seu prazo de projeto, em dias úteis", "dias", max_chars=5)
        mudar = st.form_submit_button("Atualizar texto")
    if mudar:
        if not ler_numero(dias):
            st.error("Digite só o número de dias. Exemplo: 60")
        else:
            d["dias"] = dias.strip()
    if sem_resposta():
        bloco("aviso", f"<b>Consulta incompleta.</b> Faltou verificar: {limpo(juntar(list(sem_resposta().values())))}. "
                       "Volte e tente de novo antes de enviar a proposta.")
    bloco("sub", "Texto para a sua proposta")
    bloco("pedido", limpo(texto_da_proposta()))
    botao_copiar(texto_da_proposta(), "Copiar texto", "copiar_proposta")
    st.download_button("Baixar relatório em PDF", criar_pdf(), "orgaos-a-consultar.pdf", "application/pdf",
                       type="primary")
    bloco("miudo", limpo(LIMITES))
    bloco("miudo", limpo(CREDITOS))
    if st.button("Voltar"):
        ir_para("orgaos")
    if st.button("Outro terreno"):
        st.session_state.dados = dados_vazios()
        ir_para("inicio")


# ------------------------------------------------------------
# 10. INÍCIO DO APP
# ------------------------------------------------------------
iniciar_memoria()
aplicar_visual()
{
    "inicio": tela_inicio,
    "terreno": tela_terreno,
    "orgaos": tela_orgaos,
    "proposta": tela_proposta,
}[st.session_state.etapa]()
if st.session_state.etapa != "inicio":
    guardar_rascunho()
ajudante_da_tela()









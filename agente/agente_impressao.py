#!/usr/bin/env python3
"""
Agente de Impressão
===================
Roda no PC do estabelecimento: busca os cupons na fila do servidor,
imprime e confirma. Fica com um ícone perto do relógio:
  verde    = funcionando
  amarelo  = iniciando / sem contato com o servidor
  vermelho = erro na impressora ou token recusado

Conexões (campo "impressora.conexao" no agente_config.json):
  windows  -> USB com driver instalado   endereco = nome da impressora no Windows
  rede     -> térmica Wi-Fi / Ethernet   endereco = 192.168.0.50 ou 192.168.0.50:9100
  serial   -> Bluetooth clássico / COM   endereco = COM5 ou COM5:9600
  ble      -> térmica Bluetooth BLE      endereco = MAC (só rodando pelo Python, com bleak)
  arquivo  -> SIMULAÇÃO, um .txt por cupom endereco = pasta (opcional)

Comandos:
  AgenteImpressao.exe                  roda com ícone na bandeja
  AgenteImpressao.exe --sem-icone      roda mostrando o log na tela
  AgenteImpressao.exe --teste          imprime um cupom de teste e sai
  AgenteImpressao.exe --uma-vez        busca a fila uma vez e sai
  AgenteImpressao.exe --listar-windows lista as impressoras do Windows
  AgenteImpressao.exe --versao         mostra a versão
"""
import argparse
import asyncio
import json
import logging
import logging.handlers
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime

try:
    from versao import VERSAO, REPO
except Exception:  # pragma: no cover
    VERSAO, REPO = '0.0.0-dev', 'Filipe17/agente-impressora'

NOME_EXE = 'AgenteImpressao.exe'
CONGELADO = getattr(sys, 'frozen', False)          # rodando como .exe (PyInstaller)
PASTA = os.path.dirname(os.path.abspath(sys.executable if CONGELADO else __file__))
ARQ_CONFIG = os.path.join(PASTA, 'agente_config.json')
PASTA_LOGS = os.path.join(PASTA, 'logs')

MAX_TENTATIVAS = 3       # tentativas por cupom antes de pular
TIMEOUT_ENVIO = 30       # segundos para mandar um cupom à impressora
VERIFICAR_ATUALIZACAO_SEG = 24 * 3600

CONFIG_PADRAO = {
    "_ajuda": "conexao: windows | rede | serial | ble | arquivo. "
              "tipos: [] imprime tudo, ou ['cozinha'] / ['conta'].",
    "servidor": "https://SEU-APP.up.railway.app",
    "token": "",
    "tipos": [],
    "intervalo_seg": 2,
    "atualizar_automatico": True,
    "impressora": {
        "conexao": "windows",
        "endereco": "",
        "cortar_papel": True,
        "linhas_finais": 3,
        "pausa_entre_cupons": 2,
        "segundos_por_linha": 0.08
    }
}

log = logging.getLogger('agente')


# ── Log em arquivo (logs/agente.log, guarda os 5 últimos de 1 MB) ────
def configurar_log(na_tela=True):
    os.makedirs(PASTA_LOGS, exist_ok=True)
    log.setLevel(logging.INFO)
    log.handlers.clear()
    fmt = logging.Formatter('[%(asctime)s] %(message)s', '%d/%m %H:%M:%S')
    arq = logging.handlers.RotatingFileHandler(
        os.path.join(PASTA_LOGS, 'agente.log'), maxBytes=1_000_000,
        backupCount=5, encoding='utf-8')
    arq.setFormatter(fmt)
    log.addHandler(arq)
    if na_tela and sys.stdout:
        try:
            sys.stdout.reconfigure(errors='replace')   # console sem UTF-8 não quebra o log
        except Exception:
            pass
        tela = logging.StreamHandler(sys.stdout)
        tela.setFormatter(logging.Formatter('[%(asctime)s] %(message)s', '%H:%M:%S'))
        log.addHandler(tela)


# ── Estado (o ícone mostra) ──────────────────────────────────────────
class Estado:
    CORES = {'ok': 'verde', 'iniciando': 'amarelo', 'sem_servidor': 'amarelo',
             'erro_impressora': 'vermelho', 'token': 'vermelho'}

    def __init__(self):
        self._lock = threading.Lock()
        self.situacao = 'iniciando'
        self.mensagem = 'Iniciando...'
        self.impressos = 0
        self.ultimo_cupom = None
        self.ao_mudar = None          # callback do ícone

    def mudar(self, situacao, mensagem):
        with self._lock:
            mudou = (situacao, mensagem) != (self.situacao, self.mensagem)
            self.situacao, self.mensagem = situacao, mensagem
        if mudou and self.ao_mudar:
            try:
                self.ao_mudar()
            except Exception:
                pass

    def cupom_impresso(self):
        with self._lock:
            self.impressos += 1
            self.ultimo_cupom = datetime.now()

    @property
    def cor(self):
        return self.CORES.get(self.situacao, 'amarelo')


ESTADO = Estado()


# ── Configuração ────────────────────────────────────────────────────
def carregar_config(caminho):
    if not os.path.exists(caminho):
        with open(caminho, 'w', encoding='utf-8') as f:
            json.dump(CONFIG_PADRAO, f, indent=2, ensure_ascii=False)
        raise SystemExit(f'Criei o arquivo de configuração {caminho}. '
                         'Preencha "servidor", "token" e a impressora (ou rode o instalador).')
    with open(caminho, encoding='utf-8') as f:
        cfg = json.load(f)
    imp = cfg.setdefault('impressora', {})
    for k, v in CONFIG_PADRAO['impressora'].items():
        imp.setdefault(k, v)
    cfg.setdefault('tipos', [])
    cfg.setdefault('intervalo_seg', 2)
    cfg.setdefault('atualizar_automatico', True)
    return cfg


# ── Cupom em ESC/POS ─────────────────────────────────────────────────
def sem_acentos(s):
    return ''.join(c for c in unicodedata.normalize('NFD', s)
                   if unicodedata.category(c) != 'Mn')


def cupom_bytes(texto, cortar=True, linhas_finais=4):
    b = bytearray([0x1B, 0x40])                 # inicializa
    texto = str(texto or '')

    def _txt(t):
        for ch in sem_acentos(t):
            c = ord(ch)
            b.append(c if c < 256 else 0x3F)    # fora do latin-1 vira '?'

    # O QR vem do servidor desenhado como imagem (GS v 0): esses bytes vão
    # como estão, sem tirar acentos (senão a imagem estraga).
    ini = 0
    while True:
        i = texto.find('\x1dv0', ini)
        if i < 0 or i + 8 > len(texto):
            break
        larg = ord(texto[i + 4]) + 256 * ord(texto[i + 5])
        alt = ord(texto[i + 6]) + 256 * ord(texto[i + 7])
        fim = min(len(texto), i + 8 + larg * alt)
        _txt(texto[ini:i])
        b += bytes(ord(c) & 0xFF for c in texto[i:fim])
        ini = fim
    _txt(texto[ini:])
    b += bytes([0x0A] * max(0, int(linhas_finais)))   # avança papel até a lâmina
    if cortar:
        b += bytes([0x1D, 0x56, 0x01])          # corte parcial
    return bytes(b)


# ── Impressoras ─────────────────────────────────────────────────────
class ImpressoraWindows:
    def __init__(self, endereco):
        self.nome = endereco

    async def enviar(self, dados, rotulo=''):
        def _env():
            import win32print
            nome = self.nome or win32print.GetDefaultPrinter()
            if not nome:
                raise RuntimeError('Nenhuma impressora configurada')
            h = win32print.OpenPrinter(nome)
            try:
                win32print.StartDocPrinter(h, 1, ('Cupom', None, 'RAW'))
                try:
                    win32print.StartPagePrinter(h)
                    win32print.WritePrinter(h, dados)
                    win32print.EndPagePrinter(h)
                finally:
                    win32print.EndDocPrinter(h)
            finally:
                win32print.ClosePrinter(h)
        await asyncio.to_thread(_env)

    async def fechar(self):
        pass


class ImpressoraRede:
    def __init__(self, endereco):
        if not endereco:
            raise ValueError('Informe o IP da impressora.')
        host, _, porta = endereco.partition(':')
        self.host, self.porta = host, int(porta or 9100)

    async def enviar(self, dados, rotulo=''):
        def _env():
            with socket.create_connection((self.host, self.porta), timeout=10) as s:
                s.sendall(dados)
        await asyncio.to_thread(_env)

    async def fechar(self):
        pass


class ImpressoraSerial:
    def __init__(self, endereco):
        if not endereco:
            raise ValueError('Informe a porta COM.')
        porta, _, baud = endereco.partition(':')
        self.porta, self.baud = porta, int(baud or 9600)

    async def enviar(self, dados, rotulo=''):
        def _env():
            import serial
            with serial.Serial(self.porta, self.baud, timeout=5, write_timeout=15) as s:
                s.write(dados)
                s.flush()
        await asyncio.to_thread(_env)

    async def fechar(self):
        pass


class ImpressoraBLE:
    TAM = 100   # bytes por pacote

    def __init__(self, endereco):
        if not endereco:
            raise ValueError('Informe o endereço MAC da impressora BLE.')
        try:
            import bleak  # noqa: F401
        except ImportError:
            raise RuntimeError('Bluetooth BLE não vem no .exe: rode pelo Python com "pip install bleak".')
        self.endereco = endereco
        self.cliente = None
        self.caract = None
        self.sem_resp = False

    async def _conectar(self):
        from bleak import BleakClient
        log.info(f'Conectando via BLE em {self.endereco}...')
        self.cliente = BleakClient(self.endereco)
        await self.cliente.connect(timeout=15)
        for serv in self.cliente.services:
            for c in serv.characteristics:
                if 'write-without-response' in c.properties or 'write' in c.properties:
                    self.caract = c
                    self.sem_resp = 'write-without-response' in c.properties
                    return
        raise RuntimeError('Conectou, mas sem canal de escrita.')

    async def enviar(self, dados, rotulo=''):
        if not (self.cliente and self.cliente.is_connected):
            await self._conectar()
        for i in range(0, len(dados), self.TAM):
            await self.cliente.write_gatt_char(
                self.caract, dados[i:i + self.TAM], response=not self.sem_resp)
            await asyncio.sleep(0.02)

    async def fechar(self):
        try:
            if self.cliente and self.cliente.is_connected:
                await self.cliente.disconnect()
        except Exception:
            pass
        self.cliente = None


class ImpressoraArquivo:
    """Simulação: grava cada cupom num .txt, numa pasta por dia (guarda 7 dias)."""
    DIAS_GUARDAR = 7

    def __init__(self, endereco):
        self.base = endereco or os.path.join(PASTA, 'impressoes_simuladas')

    async def enviar(self, dados, rotulo='teste'):
        texto = dados.decode('latin-1')
        texto = re.sub(r'\x1b@|\x1b!.|\x1dV\x01', '', texto, flags=re.S).rstrip('\n')
        agora = datetime.now()
        pasta_dia = os.path.join(self.base, agora.strftime('%Y-%m-%d'))
        os.makedirs(pasta_dia, exist_ok=True)
        with open(os.path.join(pasta_dia, f'{agora:%H-%M-%S}_{rotulo}.txt'), 'w', encoding='utf-8') as f:
            f.write(texto + '\n')

    async def fechar(self):
        pass


TIPOS_CONEXAO = {
    'windows': ImpressoraWindows,
    'rede': ImpressoraRede,
    'serial': ImpressoraSerial,
    'ble': ImpressoraBLE,
    'arquivo': ImpressoraArquivo,
}


def criar_impressora(cfg_imp):
    conexao = (cfg_imp.get('conexao') or '').lower().strip()
    if conexao not in TIPOS_CONEXAO:
        raise ValueError(f'Conexão "{conexao}" inválida. Use: {", ".join(TIPOS_CONEXAO)}')
    return TIPOS_CONEXAO[conexao](str(cfg_imp.get('endereco') or '').strip())


# ── Servidor ────────────────────────────────────────────────────────
def _contexto_ssl():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


_SSL_OK = _contexto_ssl()
_SSL_SEM_VERIFICAR = ssl._create_unverified_context()
_ssl_aviso_dado = False


def abrir_url(req, timeout=15):
    """Abre a URL conferindo o certificado; se o Windows não tiver os
    certificados atualizados, tenta de novo sem conferir (e avisa no log)."""
    global _ssl_aviso_dado
    try:
        return urllib.request.urlopen(req, timeout=timeout, context=_SSL_OK)
    except urllib.error.URLError as e:
        if not isinstance(getattr(e, 'reason', None), ssl.SSLError):
            raise
        if not _ssl_aviso_dado:
            log.warning('Aviso: certificado SSL não conferido (certificados do Windows desatualizados).')
            _ssl_aviso_dado = True
        return urllib.request.urlopen(req, timeout=timeout, context=_SSL_SEM_VERIFICAR)


def api(cfg, metodo, caminho, corpo=None):
    url = cfg['servidor'].rstrip('/') + caminho
    dados = json.dumps(corpo).encode('utf-8') if corpo is not None else None
    req = urllib.request.Request(url, data=dados, method=metodo)
    req.add_header('Content-Type', 'application/json')
    req.add_header('User-Agent', f'AgenteImpressao/{VERSAO}')
    if cfg.get('token'):
        req.add_header('X-Agente-Token', cfg['token'])
    with abrir_url(req) as r:
        return json.loads(r.read().decode('utf-8') or '{}')


def buscar_pendentes(cfg):
    tipos = cfg.get('tipos') or []
    # qr=imagem: o QR vem desenhado pelo servidor (algumas térmicas montam
    # mal o QR pelo comando delas e imprimem "QR CREAT ERR!")
    caminho = '/api/imprimir/pendentes?qr=imagem'
    if len(tipos) == 1:
        caminho += f'&tipo={tipos[0]}'
    jobs = api(cfg, 'GET', caminho).get('jobs', [])
    if len(tipos) > 1:
        jobs = [j for j in jobs if j.get('tipo') in tipos]
    return jobs


def confirmar(cfg, jid):
    try:
        api(cfg, 'POST', '/api/imprimir/ok', {'id': jid})
        return True
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            ESTADO.mudar('token', 'Token recusado pelo servidor')
            log.error('ERRO: servidor recusou o token. Confira "token" no config e TOKEN_AGENTE no Railway.')
        else:
            log.error(f'Falha ao confirmar cupom #{jid}: HTTP {e.code}')
    except Exception as e:
        log.error(f'Falha ao confirmar cupom #{jid}: {e}')
    return False


# ── Loop principal ──────────────────────────────────────────────────
async def _dormir(segundos, parar):
    fim = time.monotonic() + segundos
    while time.monotonic() < fim:
        if parar is not None and parar.is_set():
            return
        await asyncio.sleep(min(0.5, max(0.0, fim - time.monotonic())))


async def rodar(cfg, uma_vez=False, parar=None):
    imp = criar_impressora(cfg['impressora'])
    cortar = bool(cfg['impressora'].get('cortar_papel', True))
    linhas = cfg['impressora'].get('linhas_finais', 3)
    try:
        pausa = max(0.0, float(cfg['impressora'].get('pausa_entre_cupons', 2)))
    except (TypeError, ValueError):
        pausa = 2.0
    try:
        seg_linha = max(0.0, float(cfg['impressora'].get('segundos_por_linha', 0.08)))
    except (TypeError, ValueError):
        seg_linha = 0.08
    ultimo_impresso = 0.0
    impressos_sem_ok = set()   # imprimiu mas não confirmou -> não reimprime
    falhas = {}
    log.info('═' * 50)
    log.info(f'Agente de Impressão {VERSAO} iniciado')
    log.info(f'Conexão: {cfg["impressora"]["conexao"]} ({cfg["impressora"].get("endereco") or "padrão"})')
    log.info(f'Servidor: {cfg["servidor"]}')
    log.info(f'Tipos: {", ".join(cfg.get("tipos") or ["todos"])}')
    log.info('═' * 50)
    if not cfg.get('token'):
        log.warning('AVISO: sem token, o servidor não vai entregar os cupons.')

    sem_servidor = False
    try:
        while not (parar and parar.is_set()):
            try:
                jobs = await asyncio.to_thread(buscar_pendentes, cfg)
                if sem_servidor:
                    log.info('Contato com o servidor restabelecido.')
                sem_servidor = False
                if ESTADO.situacao in ('iniciando', 'sem_servidor', 'token'):
                    ESTADO.mudar('ok', 'Funcionando')
            except urllib.error.HTTPError as e:
                jobs = []
                if e.code in (401, 403):
                    if ESTADO.situacao != 'token':
                        log.error('ERRO: servidor recusou o token. Confira "token" no config '
                                  'e TOKEN_AGENTE no Railway.')
                    ESTADO.mudar('token', 'Token recusado pelo servidor')
                else:
                    if not sem_servidor:
                        log.error(f'Servidor respondeu HTTP {e.code}')
                    sem_servidor = True
                    ESTADO.mudar('sem_servidor', f'Servidor com erro (HTTP {e.code})')
            except Exception as e:
                jobs = []
                if not sem_servidor:
                    log.error(f'Sem contato com o servidor: {e}')
                sem_servidor = True
                ESTADO.mudar('sem_servidor', 'Sem contato com o servidor')

            for job in jobs:
                if parar and parar.is_set():
                    break
                jid = job.get('id')
                if jid in impressos_sem_ok:
                    if await asyncio.to_thread(confirmar, cfg, jid):
                        impressos_sem_ok.discard(jid)
                    continue
                if falhas.get(jid, 0) >= MAX_TENTATIVAS:
                    continue
                espera = pausa - (time.monotonic() - ultimo_impresso)
                if ultimo_impresso and espera > 0:
                    await _dormir(espera, parar)
                try:
                    dados = cupom_bytes(job.get('texto', ''), cortar, linhas)
                    rotulo = f'cupom{jid}_{job.get("tipo", "conta")}'
                    await asyncio.wait_for(imp.enviar(dados, rotulo), timeout=TIMEOUT_ENVIO)
                except Exception as e:
                    falhas[jid] = falhas.get(jid, 0) + 1
                    log.error(f'ERRO ao imprimir cupom #{jid} '
                              f'(tentativa {falhas[jid]}/{MAX_TENTATIVAS}): {e or type(e).__name__}')
                    ESTADO.mudar('erro_impressora', f'Erro na impressora: {str(e)[:60] or type(e).__name__}')
                    if falhas[jid] >= MAX_TENTATIVAS:
                        log.warning(f'Cupom #{jid} pulado após {MAX_TENTATIVAS} tentativas. '
                                    'Ele continua na fila do servidor.')
                    await imp.fechar()   # força reconectar na próxima
                    break                # impressora com problema: espera a próxima rodada
                n_linhas = str(job.get('texto', '')).count('\n') + 1 + int(linhas or 0)
                ultimo_impresso = time.monotonic() + n_linhas * seg_linha
                if ESTADO.situacao == 'erro_impressora':
                    ESTADO.mudar('ok', 'Funcionando')
                if await asyncio.to_thread(confirmar, cfg, jid):
                    ESTADO.cupom_impresso()
                    log.info(f'Cupom #{jid} ({job.get("tipo", "conta")}) impresso.')
                else:
                    impressos_sem_ok.add(jid)

            if uma_vez:
                break
            await _dormir(max(1.0, float(cfg.get('intervalo_seg', 2))), parar)
    finally:
        await imp.fechar()
        log.info('Agente parado.')


async def imprimir_teste(cfg):
    imp = criar_impressora(cfg['impressora'])
    try:
        texto = ('        TESTE OK\n  Agente de impressao\n      funcionando!\n'
                 f'   versao {VERSAO}\n')
        await asyncio.wait_for(
            imp.enviar(cupom_bytes(texto, cfg['impressora'].get('cortar_papel', True),
                                   cfg['impressora'].get('linhas_finais', 3)), 'teste'),
            timeout=TIMEOUT_ENVIO)
        log.info('Teste enviado para a impressora.')
    finally:
        await imp.fechar()


# ── Atualização automática (GitHub Releases) ────────────────────────
def _versao_tupla(v):
    return tuple(int(x) for x in re.findall(r'\d+', str(v))[:3]) or (0,)


def ultima_versao():
    """(versao, url_do_exe) da última release no GitHub, ou None.
    Usa o redirecionamento de /releases/latest (a API limita 60 pedidos/hora)."""
    req = urllib.request.Request(f'https://github.com/{REPO}/releases/latest',
                                 headers={'User-Agent': f'AgenteImpressao/{VERSAO}'}, method='HEAD')
    with abrir_url(req, timeout=20) as r:
        final = r.geturl()
    m = re.search(r'/releases/tag/([^/?#]+)', final)
    if not m:
        return None
    tag = m.group(1)
    return tag.lstrip('v'), f'https://github.com/{REPO}/releases/download/{tag}/{NOME_EXE}'


def baixar_arquivo(url, destino):
    req = urllib.request.Request(url, headers={'User-Agent': f'AgenteImpressao/{VERSAO}'})
    tmp = destino + '.baixando'
    with abrir_url(req, timeout=120) as r, open(tmp, 'wb') as f:
        while True:
            bloco = r.read(65536)
            if not bloco:
                break
            f.write(bloco)
    with open(tmp, 'rb') as f:
        if f.read(2) != b'MZ':           # todo .exe do Windows começa com MZ
            os.remove(tmp)
            raise RuntimeError('arquivo baixado não é um .exe válido')
    os.replace(tmp, destino)


def limpar_versao_antiga():
    for nome in os.listdir(PASTA):
        if nome.endswith('.old') or nome.endswith('.baixando'):
            try:
                os.remove(os.path.join(PASTA, nome))
            except OSError:
                pass


# ── Uma instância só por PC ─────────────────────────────────────────
_mutex = None


def pegar_instancia_unica():
    global _mutex
    try:
        import win32event, win32api, winerror
        _mutex = win32event.CreateMutex(None, False, 'Local\\AgenteImpressaoDM')
        return win32api.GetLastError() != winerror.ERROR_ALREADY_EXISTS
    except ImportError:
        return True


def soltar_instancia_unica():
    global _mutex
    if _mutex is not None:
        try:
            import win32api
            win32api.CloseHandle(_mutex)
        except Exception:
            pass
        _mutex = None


# ── Aplicativo com ícone na bandeja ─────────────────────────────────
class App:
    def __init__(self, cfg, com_icone=True):
        self.cfg = cfg
        self.com_icone = com_icone
        self.parar = threading.Event()
        self.icone = None
        self.thread_loop = None
        self.reiniciar_exe = None    # caminho do .exe para abrir ao sair (atualização)

    # Imagem do ícone: círculo colorido com uma "impressora" branca
    @staticmethod
    def imagem(cor):
        from PIL import Image, ImageDraw
        cores = {'verde': (22, 163, 74), 'amarelo': (234, 179, 8), 'vermelho': (220, 38, 38)}
        img = Image.new('RGBA', (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.ellipse((2, 2, 62, 62), fill=cores.get(cor, cores['amarelo']))
        d.rectangle((20, 14, 44, 26), fill='white')                 # papel
        d.rounded_rectangle((12, 24, 52, 44), radius=4, fill='white')  # corpo
        d.rectangle((20, 38, 44, 52), fill='white')                 # cupom saindo
        d.rectangle((22, 42, 42, 44), fill=cores.get(cor, cores['amarelo']))
        return img

    def _titulo(self):
        t = f'Agente de Impressão {VERSAO}\n{ESTADO.mensagem}'
        if ESTADO.impressos:
            t += f'\nCupons impressos: {ESTADO.impressos}'
        return t[:127]

    def atualizar_icone(self):
        if self.icone:
            self.icone.icon = self.imagem(ESTADO.cor)
            self.icone.title = self._titulo()

    def _rodar_loop(self):
        while not self.parar.is_set():
            try:
                asyncio.run(rodar(self.cfg, parar=self.parar))
            except Exception as e:
                log.exception(f'Erro inesperado no agente: {e}')
                ESTADO.mudar('erro_impressora', f'Erro: {str(e)[:60]}')
                for _ in range(20):          # tenta de novo em 10 s
                    if self.parar.is_set():
                        break
                    time.sleep(0.5)

    def _verificar_atualizacao(self):
        if not CONGELADO or 'dev' in VERSAO or not self.cfg.get('atualizar_automatico', True):
            return
        espera = 60
        while not self.parar.wait(espera):
            espera = VERIFICAR_ATUALIZACAO_SEG
            try:
                ult = ultima_versao()
                if not ult or _versao_tupla(ult[0]) <= _versao_tupla(VERSAO):
                    continue
                log.info(f'Nova versão {ult[0]} encontrada. Baixando...')
                atual = sys.executable
                novo = atual + '.novo'
                baixar_arquivo(ult[1], novo)
                os.replace(atual, atual + '.old')   # Windows deixa renomear o .exe em uso
                try:
                    os.replace(novo, atual)
                except OSError:
                    os.replace(atual + '.old', atual)
                    raise
                log.info(f'Atualizado para {ult[0]}. Reiniciando...')
                self.reiniciar_exe = atual
                self.sair()
                return
            except Exception as e:
                log.warning(f'Não foi possível verificar/baixar atualização: {e}')

    def imprimir_teste(self, *_):
        def _t():
            try:
                asyncio.run(imprimir_teste(self.cfg))
            except Exception as e:
                log.error(f'Erro no teste de impressão: {e}')
                ESTADO.mudar('erro_impressora', f'Erro no teste: {str(e)[:60]}')
        threading.Thread(target=_t, daemon=True).start()

    @staticmethod
    def abrir_logs(*_):
        os.startfile(PASTA_LOGS)

    def sair(self, *_):
        self.parar.set()
        if self.icone:
            self.icone.stop()

    def executar(self):
        log.info(f'Pasta: {PASTA}')
        limpar_versao_antiga()
        self.thread_loop = threading.Thread(target=self._rodar_loop, daemon=True)
        self.thread_loop.start()
        threading.Thread(target=self._verificar_atualizacao, daemon=True).start()
        if self.com_icone:
            import pystray
            ESTADO.ao_mudar = self.atualizar_icone
            menu = pystray.Menu(
                pystray.MenuItem(lambda _: ESTADO.mensagem, None, enabled=False),
                pystray.MenuItem(f'Versão {VERSAO}', None, enabled=False),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem('Imprimir teste', self.imprimir_teste),
                pystray.MenuItem('Abrir pasta de logs', self.abrir_logs),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem('Sair', self.sair),
            )
            self.icone = pystray.Icon('AgenteImpressao', self.imagem(ESTADO.cor),
                                      self._titulo(), menu)
            self.icone.run()
        else:
            try:
                while not self.parar.is_set():
                    time.sleep(0.5)
            except KeyboardInterrupt:
                log.info('Interrompido (Ctrl+C).')
                self.parar.set()
        if self.thread_loop:
            self.thread_loop.join(timeout=TIMEOUT_ENVIO + 5)
        if self.reiniciar_exe:
            soltar_instancia_unica()
            subprocess.Popen([self.reiniciar_exe] + sys.argv[1:], cwd=PASTA,
                             creationflags=getattr(subprocess, 'DETACHED_PROCESS', 0)
                             | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0),
                             close_fds=True)


# ── Listagens ───────────────────────────────────────────────────────
def saida(txt=''):
    """Escreve na tela. No .exe sem console sys.stdout é None: escreve
    direto na saída que o programa que chamou estiver lendo (se houver)."""
    if sys.stdout:
        print(txt, flush=True)
    else:
        try:
            os.write(1, (str(txt) + '\n').encode('utf-8', 'replace'))
        except OSError:
            pass


def listar_windows():
    import win32print
    padrao = win32print.GetDefaultPrinter()
    for p in win32print.EnumPrinters(win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS, None, 2):
        nome = p['pPrinterName']
        saida(f'  {nome}   (porta {p["pPortName"]}){"   (padrão)" if nome == padrao else ""}')


def listar_serial():
    from serial.tools import list_ports
    portas = list(list_ports.comports())
    if not portas:
        saida('Nenhuma porta COM encontrada.')
    for p in portas:
        saida(f'  {p.device}   {p.description}')


def main():
    ap = argparse.ArgumentParser(description='Agente de impressão')
    ap.add_argument('--config', default=ARQ_CONFIG)
    ap.add_argument('--teste', action='store_true', help='imprime um cupom de teste e sai')
    ap.add_argument('--uma-vez', action='store_true', help='busca a fila uma vez e sai')
    ap.add_argument('--sem-icone', action='store_true', help='roda sem ícone, com log na tela')
    ap.add_argument('--listar-windows', action='store_true')
    ap.add_argument('--listar-serial', action='store_true')
    ap.add_argument('--versao', action='store_true')
    a = ap.parse_args()

    if a.versao:
        saida(VERSAO)
        return
    if a.listar_windows:
        return listar_windows()
    if a.listar_serial:
        return listar_serial()

    configurar_log(na_tela=True)
    try:
        cfg = carregar_config(a.config)
        if a.teste:
            return asyncio.run(imprimir_teste(cfg))
        if a.uma_vez:
            return asyncio.run(rodar(cfg, uma_vez=True))
        if not pegar_instancia_unica():
            log.info('O agente já está aberto neste PC. Esta cópia foi fechada.')
            return
        App(cfg, com_icone=not a.sem_icone).executar()
    except SystemExit as e:
        if e.code not in (None, 0):
            log.error(str(e.code))
        raise
    except Exception as e:
        log.exception(f'ERRO: {e}')
        sys.exit(1)


if __name__ == '__main__':
    main()

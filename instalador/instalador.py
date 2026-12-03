#!/usr/bin/env python3
"""
Instalador do Agente de Impressão
=================================
Num PC sem nada instalado:
  1. baixa a última versão do AgenteImpressao.exe do GitHub
  2. encontra a impressora (e instala com o driver do Windows se precisar)
  3. pergunta o endereço do sistema e o token e confere no servidor
  4. imprime um cupom de teste
  5. cria a tarefa agendada: o agente abre sozinho quando o Windows
     inicia e volta sozinho em até 5 minutos se fechar ou travar

Uso:
  InstalarAgente.exe                  instalação guiada (perguntas na tela)
  InstalarAgente.exe --desinstalar    tira a tarefa agendada e fecha o agente

Opções para instalar sem perguntas (todas opcionais):
  --pasta C:\\AgenteImpressao  --servidor URL  --token TOKEN  --impressora NOME|COM4|IP
  --exe-local CAMINHO (usa este .exe em vez de baixar)  --sem-teste  --sem-tarefa  --sim
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

AQUI = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, 'frozen', False) else __file__))
sys.path.insert(0, os.path.join(AQUI, '..', 'agente'))
try:
    from versao import VERSAO, REPO
except Exception:  # pragma: no cover
    VERSAO, REPO = '0.0.0-dev', 'Filipe17/agente-impressora'

PASTA_PADRAO = r'C:\AgenteImpressao'
NOME_EXE = 'AgenteImpressao.exe'
NOME_TAREFA = 'AgenteImpressao'
SEM_JANELA = getattr(subprocess, 'CREATE_NO_WINDOW', 0)

# Impressoras do Windows que nunca são térmicas
_VIRTUAIS = re.compile(r'pdf|onenote|xps|fax|anydesk|teamviewer|send to|enviar para|nul:', re.I)
# Nomes comuns de térmicas
_TERMICA = re.compile(r'pos|80|58|t[eé]rmic|thermal|tm-|elgin|bematech|daruma|zj|xp-|epson|i9|mp-?4200|generic', re.I)

args = None
_log_arq = None


# ── Tela e log ──────────────────────────────────────────────────────
def falar(msg=''):
    print(msg, flush=True)
    if _log_arq:
        try:
            _log_arq.write(time.strftime('[%d/%m %H:%M:%S] ') + msg + '\n')
            _log_arq.flush()
        except Exception:
            pass


def titulo(t):
    falar()
    falar('─' * 60)
    falar(f'  {t}')
    falar('─' * 60)


def perguntar(msg, padrao=''):
    if args.sim:
        return padrao
    r = input(f'{msg}{f" [{padrao}]" if padrao else ""}: ').strip()
    return r or padrao


def sim_ou_nao(msg, padrao=True):
    if args.sim:
        return padrao
    r = input(f'{msg} ({"S/n" if padrao else "s/N"}): ').strip().lower()
    if not r:
        return padrao
    return r.startswith('s') or r.startswith('y')


def parar_com_erro(msg):
    falar()
    falar(f'❌ {msg}')
    falar('   A instalação não terminou. Corrija e rode o instalador de novo.')
    if not args.sim:
        input('\nAperte Enter para fechar...')
    sys.exit(1)


def powershell(comando, timeout=120):
    r = subprocess.run(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', comando],
                       capture_output=True, text=True, timeout=timeout, creationflags=SEM_JANELA)
    return r.returncode, (r.stdout or '').strip(), (r.stderr or '').strip()


def _ps_texto(s):
    """Texto entre aspas simples no PowerShell."""
    return "'" + str(s).replace("'", "''") + "'"


# ── Internet ────────────────────────────────────────────────────────
def abrir_url(req, timeout=30):
    import ssl
    try:
        import certifi
        ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        ctx = ssl.create_default_context()
    try:
        return urllib.request.urlopen(req, timeout=timeout, context=ctx)
    except urllib.error.URLError as e:
        if not isinstance(getattr(e, 'reason', None), ssl.SSLError):
            raise
        return urllib.request.urlopen(req, timeout=timeout, context=ssl._create_unverified_context())


def ultima_tag():
    """Tag da última versão, pelo redirecionamento de /releases/latest.
    Não usa a API do GitHub, que limita a 60 pedidos por hora por internet."""
    req = urllib.request.Request(f'https://github.com/{REPO}/releases/latest',
                                 headers={'User-Agent': 'InstalarAgente'}, method='HEAD')
    with abrir_url(req) as r:
        final = r.geturl()
    m = re.search(r'/releases/tag/([^/?#]+)', final)
    if not m:
        raise RuntimeError('não achei a última versão no GitHub')
    return m.group(1)


def baixar_agente(destino):
    tag = ultima_tag()
    url = f'https://github.com/{REPO}/releases/download/{tag}/{NOME_EXE}'
    rel = {'tag_name': tag}
    falar(f'   Versão {rel.get("tag_name", "?")} — baixando...')
    tmp = destino + '.baixando'
    with abrir_url(urllib.request.Request(url, headers={'User-Agent': 'InstalarAgente'}), timeout=300) as r, \
            open(tmp, 'wb') as f:
        shutil.copyfileobj(r, f)
    with open(tmp, 'rb') as f:
        if f.read(2) != b'MZ':
            os.remove(tmp)
            raise RuntimeError('o arquivo baixado não é um .exe válido')
    os.replace(tmp, destino)
    return rel.get('tag_name', '')


def conferir_servidor(servidor, token):
    """(ok, mensagem) — usa a mesma rota que o agente usa para buscar os cupons."""
    req = urllib.request.Request(servidor.rstrip('/') + '/api/imprimir/pendentes',
                                 headers={'X-Agente-Token': token, 'User-Agent': 'InstalarAgente'})
    try:
        with abrir_url(req, timeout=20) as r:
            dados = json.loads(r.read().decode('utf-8') or '{}')
        return True, f'conectado (cupons na fila agora: {len(dados.get("jobs", []))})'
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return False, 'o servidor recusou o token (confira TOKEN_AGENTE no Railway)'
        if e.code == 404:
            return False, 'esse endereço não é do sistema (rota de impressão não encontrada)'
        if e.code == 400:
            return False, 'o servidor recusou o pedido (HTTP 400): confira se o token foi colado certo'
        return False, f'o servidor respondeu com erro HTTP {e.code}'
    except Exception as e:
        return False, f'sem contato com o servidor ({e})'


def limpar_token(t):
    """Tira espaços e caracteres invisíveis (ex.: Ctrl+V vira \x16 em alguns consoles)."""
    return ''.join(c for c in (t or '') if c.isprintable() and not c.isspace())


def normalizar_servidor(s):
    s = (s or '').strip().rstrip('/')
    if s and not re.match(r'^https?://', s, re.I):
        s = 'https://' + s
    return s + '/' if s else ''


# ── Agente antigo (versão em Python) ────────────────────────────────
def parar_agentes():
    """Fecha o agente novo (.exe) e o antigo (Python + ícone em PowerShell)."""
    powershell(f'Stop-ScheduledTask -TaskName {_ps_texto(NOME_TAREFA)} -ErrorAction SilentlyContinue')
    subprocess.run(['taskkill', '/F', '/IM', NOME_EXE], capture_output=True, creationflags=SEM_JANELA)
    powershell("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*agente_impressao.py*' "
               "-or $_.CommandLine -like '*agente_com_icone.ps1*' } | "
               "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")


def tirar_atalho_antigo(pasta):
    """O agente antigo abria por um atalho na inicialização; a tarefa agendada substitui."""
    ini = os.path.join(os.environ.get('APPDATA', ''), r'Microsoft\Windows\Start Menu\Programs\Startup')
    lnk = os.path.join(ini, 'Agente de Impressao.lnk')
    if os.path.exists(lnk):
        destino = os.path.join(pasta, 'Agente de Impressao (atalho antigo).lnk')
        try:
            shutil.move(lnk, destino)
            falar('   Atalho antigo da inicialização guardado na pasta do agente.')
        except OSError as e:
            falar(f'   Aviso: não consegui tirar o atalho antigo da inicialização ({e}).')


# ── Impressora ──────────────────────────────────────────────────────
def impressoras_windows():
    import win32print
    lista = []
    for p in win32print.EnumPrinters(win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS, None, 2):
        nome, porta = p['pPrinterName'], p['pPortName'] or ''
        if _VIRTUAIS.search(nome) or _VIRTUAIS.search(porta) or porta.upper().startswith('PORTPROMPT'):
            continue
        lista.append({'nome': nome, 'porta': porta, 'termica': bool(_TERMICA.search(nome))})
    lista.sort(key=lambda x: (not x['termica'], not x['porta'].upper().startswith('USB'), x['nome']))
    return lista


def portas_usb_livres():
    """Portas USB de impressora (USB001...) ligadas a um aparelho sem impressora instalada."""
    cod, saida, _ = powershell(
        "$usadas = (Get-Printer).PortName; "
        "Get-PrinterPort | Where-Object { $_.Name -like 'USB*' -and $usadas -notcontains $_.Name } | "
        "ForEach-Object { $_.Name }")
    return [l.strip() for l in saida.splitlines() if l.strip()] if cod == 0 else []


def instalar_impressora_generica(porta, nome='POS-80'):
    falar(f'   Instalando a impressora "{nome}" na porta {porta} com o driver "Generic / Text Only"...')
    cod, _, err = powershell(
        "Add-PrinterDriver -Name 'Generic / Text Only' -ErrorAction SilentlyContinue; "
        f"Add-Printer -Name {_ps_texto(nome)} -DriverName 'Generic / Text Only' -PortName {_ps_texto(porta)}")
    if cod != 0:
        raise RuntimeError(err or 'não foi possível adicionar a impressora (rode como administrador)')
    return nome


def portas_com():
    """Portas COM do PC: [{'porta': 'COM4', 'nome': 'MY-7779', 'bluetooth': True}, ...].
    Nas portas Bluetooth, o nome é o do aparelho pareado. As portas Bluetooth de
    ENTRADA (sem aparelho, MAC 000000000000) ficam de fora: não servem para imprimir."""
    cod, saida, _ = powershell(
        "$bt = @{}; Get-PnpDevice -Class Bluetooth -ErrorAction SilentlyContinue | "
        "Where-Object { $_.InstanceId -match 'DEV_([0-9A-F]{12})' } | "
        "ForEach-Object { $null = $_.InstanceId -match 'DEV_([0-9A-F]{12})'; $bt[$matches[1]] = $_.FriendlyName }; "
        "Get-CimInstance Win32_PnPEntity | Where-Object { $_.Name -match '\\((COM\\d+)\\)' } | ForEach-Object { "
        "  $null = $_.Name -match '\\((COM\\d+)\\)'; $com = $matches[1]; $id = [string]$_.PNPDeviceID; "
        "  if ($id -like 'BTHENUM*') { "
        "    if ($id -match '&([0-9A-F]{12})_') { $mac = $matches[1] } else { $mac = '' }; "
        "    if (-not $mac -or $mac -eq '000000000000') { return }; "
        "    $n = $bt[$mac]; if (-not $n) { $n = 'Bluetooth ' + $mac }; \"$com`t$n`t1\" "
        "  } else { \"$com`t$($_.Name)`t0\" } }")
    lista = []
    if cod == 0:
        for linha in saida.splitlines():
            partes = linha.strip().split('\t')
            if len(partes) == 3:
                lista.append({'porta': partes[0], 'nome': partes[1], 'bluetooth': partes[2] == '1'})
    lista.sort(key=lambda x: (not x['bluetooth'], int(re.sub(r'\D', '', x['porta']) or 0)))
    return lista


def escolher_bluetooth():
    """('serial', 'COM4', 'MY-7779 (Bluetooth, COM4)') ou None para voltar."""
    while True:
        falar()
        falar('   Para impressora Bluetooth: ligue a impressora e pareie no Windows antes')
        falar('   (Configurações → Bluetooth e dispositivos → Adicionar dispositivo; PIN 0000 ou 1234).')
        portas = portas_com()
        if not portas:
            falar('   Nenhuma porta COM encontrada (nenhuma impressora Bluetooth pareada).')
            if not sim_ou_nao('   Já pareei. Procurar de novo?'):
                return None
            continue
        falar('   Portas encontradas:')
        for i, p in enumerate(portas, 1):
            tipo = 'Bluetooth' if p['bluetooth'] else 'serial'
            falar(f'     {i}. {p["nome"]}   ({tipo}, {p["porta"]})')
        falar('     0. Voltar')
        esc = perguntar('   Digite o número da impressora', '1')
        if esc == '0':
            return None
        if esc.isdigit() and 1 <= int(esc) <= len(portas):
            p = portas[int(esc) - 1]
            tipo = 'Bluetooth' if p['bluetooth'] else 'serial'
            return 'serial', p['porta'], f'{p["nome"]} ({tipo}, {p["porta"]})'
        falar('   Número inválido.')


def escolher_rede():
    """('rede', '192.168.0.100:9100', ...) ou None para voltar."""
    while True:
        ip = perguntar('   IP da impressora (ex.: 192.168.0.100; Enter para voltar)').replace(' ', '')
        if not ip:
            return None
        if re.fullmatch(r'[A-Za-z0-9.\-]+(:\d{1,5})?', ip):
            return 'rede', ip, f'rede {ip}'
        falar('   Endereço inválido.')


def impressora_informada(texto):
    """--impressora: nome no Windows, COM4 (serial/Bluetooth) ou IP (rede)."""
    t = texto.strip()
    if re.fullmatch(r'COM\d+(:\d+)?', t, re.I):
        return 'serial', t.upper(), t.upper()
    if re.fullmatch(r'\d{1,3}(\.\d{1,3}){3}(:\d{1,5})?', t):
        return 'rede', t, f'rede {t}'
    return 'windows', t, t


def escolher_impressora():
    """(conexao, endereco, rotulo)."""
    titulo('2/5  Impressora')
    if args.impressora:
        falar(f'   Usando a impressora informada: {args.impressora}')
        return impressora_informada(args.impressora)
    while True:
        lista = impressoras_windows()
        termicas = [p for p in lista if p['termica']]
        if len(termicas) == 1 and sim_ou_nao(
                f'   Encontrei a impressora "{termicas[0]["nome"]}" (porta {termicas[0]["porta"]}). Usar esta?'):
            return 'windows', termicas[0]['nome'], termicas[0]['nome']
        if args.sim and len(termicas) == 1:
            return 'windows', termicas[0]['nome'], termicas[0]['nome']
        if args.sim and not lista:
            parar_com_erro('Sem impressora para configurar (use --impressora).')
        if lista:
            falar('   Impressoras instaladas no Windows:')
            for i, p in enumerate(lista, 1):
                falar(f'     {i}. {p["nome"]}   (porta {p["porta"]}){"  ← térmica" if p["termica"] else ""}')
        else:
            falar('   Nenhuma impressora instalada no Windows.')
        falar('     B. Impressora Bluetooth (ou porta COM)')
        falar('     R. Impressora de rede (por IP)')
        falar('     0. Impressora USB que não está na lista (instalar agora)')
        esc = perguntar('   Digite o número ou a letra', '1' if lista else 'B').strip().upper()
        if esc.isdigit() and 1 <= int(esc) <= len(lista):
            p = lista[int(esc) - 1]
            return 'windows', p['nome'], p['nome']
        if esc == 'B':
            r = escolher_bluetooth()
            if r:
                return r
            continue
        if esc == 'R':
            r = escolher_rede()
            if r:
                return r
            continue
        if esc != '0':
            falar('   Opção inválida.')
            continue
        # "0": tenta instalar pelo aparelho USB ligado
        livres = portas_usb_livres()
        if livres:
            falar(f'   O Windows vê um aparelho de impressora USB sem impressora instalada (porta {livres[0]}).')
            if sim_ou_nao('   Instalar a impressora agora com o driver do Windows?'):
                try:
                    nome = instalar_impressora_generica(livres[0])
                    return 'windows', nome, nome
                except Exception as e:
                    falar(f'   ❌ {e}')
        else:
            falar('   Nenhum aparelho de impressora USB encontrado.')
            falar('   • Confira se a impressora está LIGADA e com o cabo USB no PC.')
            falar('   • Se o fabricante mandou um driver (CD/pendrive/site), instale ele agora.')
        if not sim_ou_nao('   Procurar de novo?'):
            parar_com_erro('Sem impressora para configurar.')


# ── Tarefa agendada ─────────────────────────────────────────────────
def criar_tarefa(exe, pasta):
    """Dois gatilhos:
      1. quando o usuário entra no Windows -> abre o agente;
      2. a cada 5 minutos, desde agora, para sempre -> se o agente fechou ou
         travou, abre de novo; se está aberto, nada acontece (IgnoreNew).
    (A repetição dentro do gatilho de logon só conta depois de um logon,
    por isso o segundo gatilho.) Com LogonType Interactive a tarefa só roda
    com o usuário logado."""
    ps = (
        f"$u = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name; "
        f"$a = New-ScheduledTaskAction -Execute {_ps_texto(exe)} -WorkingDirectory {_ps_texto(pasta)}; "
        f"$t1 = New-ScheduledTaskTrigger -AtLogOn -User $u; "
        f"$t2 = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) "
        f"-RepetitionInterval (New-TimeSpan -Minutes 5); "
        f"$t = @($t1, $t2); "
        f"$s = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) "
        f"-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable "
        f"-RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1); "
        f"$p = New-ScheduledTaskPrincipal -UserId $u -LogonType Interactive -RunLevel Limited; "
        f"Register-ScheduledTask -TaskName {_ps_texto(NOME_TAREFA)} -Action $a -Trigger $t -Settings $s "
        f"-Principal $p -Description 'Agente de Impressao: imprime os cupons do sistema' -Force | Out-Null; "
        f"Start-ScheduledTask -TaskName {_ps_texto(NOME_TAREFA)}"
    )
    cod, _, err = powershell(ps)
    if cod != 0:
        raise RuntimeError(err or 'erro ao criar a tarefa agendada')


def desinstalar():
    titulo('Desinstalar o Agente de Impressão')
    powershell(f'Unregister-ScheduledTask -TaskName {_ps_texto(NOME_TAREFA)} -Confirm:$false -ErrorAction SilentlyContinue')
    subprocess.run(['taskkill', '/F', '/IM', NOME_EXE], capture_output=True, creationflags=SEM_JANELA)
    falar('✅ Tarefa agendada removida e agente fechado.')
    falar(f'   A pasta {args.pasta} não foi apagada (tem a configuração e os logs).')


# ── Instalação ──────────────────────────────────────────────────────
def instalar():
    pasta = args.pasta
    exe = os.path.join(pasta, NOME_EXE)
    arq_cfg = os.path.join(pasta, 'agente_config.json')

    titulo('1/5  Baixar o agente')
    os.makedirs(os.path.join(pasta, 'logs'), exist_ok=True)
    if not args.sem_tarefa:
        parar_agentes()
        time.sleep(1)
    try:
        if args.exe_local:
            shutil.copyfile(args.exe_local, exe)
            falar(f'   Copiado de {args.exe_local}')
        else:
            baixar_agente(exe)
        falar(f'   ✅ {exe}')
    except Exception as e:
        if os.path.exists(exe):
            falar(f'   Aviso: não consegui baixar a versão nova ({e}). Vou usar a que já está na pasta.')
        else:
            parar_com_erro(f'Não consegui baixar o agente: {e}')

    cfg = {}
    if os.path.exists(arq_cfg):
        try:
            with open(arq_cfg, encoding='utf-8') as f:
                cfg = json.load(f)
        except Exception:
            cfg = {}

    conexao, endereco, impressora = escolher_impressora()
    falar(f'   ✅ Impressora: {impressora}')

    titulo('3/5  Sistema (servidor e token)')
    servidor = normalizar_servidor(args.servidor or '')
    token = args.token or ''
    if not servidor and cfg.get('servidor') and cfg.get('token') and 'SEU-APP' not in cfg['servidor']:
        if sim_ou_nao(f'   Já existe configuração para {cfg["servidor"]}. Manter servidor e token?'):
            servidor, token = cfg['servidor'], cfg['token']
    while True:
        if not servidor:
            servidor = normalizar_servidor(perguntar('   Endereço do sistema (ex.: https://minhaloja.up.railway.app)'))
        if not token:
            token = args.token if args.sim else perguntar('   Token do agente (TOKEN_AGENTE do Railway)')
        token = limpar_token(token)
        if not servidor or not token:
            if args.sim:
                parar_com_erro('Informe --servidor e --token.')
            falar('   Endereço e token são obrigatórios.')
            continue
        falar('   Conferindo no servidor...')
        ok, msg = conferir_servidor(servidor, token)
        if ok:
            falar(f'   ✅ {msg}')
            break
        falar(f'   ❌ {msg}')
        if args.sim or not sim_ou_nao('   Tentar de novo?'):
            parar_com_erro('Servidor ou token não conferem.')
        if 'token' in msg:
            token = ''
        else:
            servidor = ''

    # Grava a configuração (mantém outros campos que já existirem)
    imp = dict(cfg.get('impressora') or {})
    imp.update({'conexao': conexao, 'endereco': endereco})
    for k, v in {'cortar_papel': True, 'linhas_finais': 3, 'pausa_entre_cupons': 2,
                 'segundos_por_linha': 0.08}.items():
        imp.setdefault(k, v)
    cfg.update({'servidor': servidor, 'token': token, 'impressora': imp})
    cfg.setdefault('tipos', [])
    cfg.setdefault('intervalo_seg', 2)
    cfg.setdefault('atualizar_automatico', True)
    cfg['_ajuda'] = ("conexao: windows | rede | serial | ble | arquivo. "
                     "tipos: [] imprime tudo, ou ['cozinha'] / ['conta'].")
    with open(arq_cfg, 'w', encoding='utf-8') as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    falar(f'   ✅ Configuração salva em {arq_cfg}')

    titulo('4/5  Teste de impressão')
    if args.sem_teste:
        falar('   (pulado)')
    else:
        while True:
            r = subprocess.run([exe, '--teste', '--config', arq_cfg], capture_output=True, text=True,
                               timeout=90, cwd=pasta, creationflags=SEM_JANELA)
            if r.returncode != 0:
                falar(f'   ❌ Erro ao imprimir: {(r.stderr or r.stdout or "").strip()[-300:]}')
            else:
                falar(f'   Cupom "TESTE OK" mandado para "{impressora}".')
            if sim_ou_nao('   Saiu o papel na impressora?'):
                break
            falar('   Confira: impressora ligada, tampa fechada, papel com o lado térmico para fora.')
            if not sim_ou_nao('   Testar de novo?'):
                falar('   Seguindo mesmo assim. Depois use "Imprimir teste" no ícone do agente.')
                break

    titulo('5/5  Iniciar com o Windows')
    if args.sem_tarefa:
        falar('   (pulado)')
    else:
        tirar_atalho_antigo(pasta)
        try:
            criar_tarefa(exe, pasta)
            falar('   ✅ Tarefa "AgenteImpressao" criada: o agente abre sozinho quando o Windows iniciar')
            falar('      e volta sozinho em até 5 minutos se fechar ou travar.')
            falar('   ✅ Agente aberto agora (ícone perto do relógio).')
        except Exception as e:
            falar(f'   ❌ Não consegui criar a tarefa agendada: {e}')
            falar(f'      Abra o agente à mão: {exe}')

    falar()
    falar('═' * 60)
    falar('  ✅ INSTALAÇÃO CONCLUÍDA')
    falar('═' * 60)
    falar(f'  Pasta: {pasta}')
    falar(f'  Impressora: {impressora}')
    falar(f'  Sistema: {servidor}')
    falar('  Ícone perto do relógio: verde = funcionando, amarelo = sem servidor,')
    falar('  vermelho = erro na impressora ou token. Clique com o botão direito para')
    falar('  imprimir um teste ou abrir os logs.')
    falar()
    falar('  ⚠️  Deixe só UM PC com agente ligado para cada sistema: com dois, os cupons')
    falar('     se dividem entre eles.')


def main():
    global args, _log_arq
    for _f in (sys.stdout, sys.stderr):
        try:
            _f.reconfigure(errors='replace')   # console sem UTF-8 não quebra os textos
        except Exception:
            pass
    ap = argparse.ArgumentParser(description='Instalador do Agente de Impressão')
    ap.add_argument('--pasta', default=PASTA_PADRAO)
    ap.add_argument('--servidor')
    ap.add_argument('--token')
    ap.add_argument('--impressora')
    ap.add_argument('--exe-local')
    ap.add_argument('--sem-teste', action='store_true')
    ap.add_argument('--sem-tarefa', action='store_true')
    ap.add_argument('--sim', action='store_true', help='não pergunta nada (usa o padrão)')
    ap.add_argument('--desinstalar', action='store_true')
    args = ap.parse_args()

    falar('═' * 60)
    falar(f'  INSTALADOR DO AGENTE DE IMPRESSÃO  (versão {VERSAO})')
    falar('═' * 60)
    if args.desinstalar:
        desinstalar()
    else:
        os.makedirs(os.path.join(args.pasta, 'logs'), exist_ok=True)
        _log_arq = open(os.path.join(args.pasta, 'logs', 'instalador.log'), 'a', encoding='utf-8')
        instalar()
    if not args.sim:
        input('\nAperte Enter para fechar...')


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('\nCancelado.')
        sys.exit(1)

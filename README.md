# Agente de Impressão

Imprime sozinho os cupons do sistema (cozinha e conta) numa impressora térmica
ligada no PC do estabelecimento.

O agente busca os cupons na fila do servidor (`/api/imprimir/pendentes`), imprime e
confirma (`/api/imprimir/ok`). Ele se identifica pelo token, que precisa ser igual à
variável `TOKEN_AGENTE` do Railway.

## Instalar num PC novo

1. Baixe o **`InstalarAgente.exe`** da [última versão](https://github.com/Filipe17/agente-impressora/releases/latest).
2. Ligue a impressora no USB e dê dois cliques no instalador.
3. Responda o que ele pedir: endereço do sistema e token.

O instalador faz o resto:

| Passo | O que faz |
|---|---|
| 1 | Baixa o `AgenteImpressao.exe` para `C:\AgenteImpressao` |
| 2 | Acha a impressora. Se ela não estiver instalada mas o aparelho USB estiver ligado, instala com o driver do Windows. Também aceita impressora **Bluetooth** (opção B: lista os aparelhos pareados e a porta COM de cada um) e **de rede** (opção R: digita o IP) |
| 3 | Confere o endereço e o token no servidor |
| 4 | Imprime um cupom "TESTE OK" |
| 5 | Cria a tarefa agendada **AgenteImpressao**: abre o agente quando o Windows inicia e volta a abrir em até 5 minutos se ele fechar ou travar |

Não precisa ter Python instalado: o `.exe` já leva tudo dentro.

Se o Windows mostrar "O Windows protegeu o computador", clique em **Mais informações → Executar assim mesmo**.
O aviso aparece porque o `.exe` não tem assinatura digital.

Para desinstalar: `InstalarAgente.exe --desinstalar`. Isso tira a tarefa e fecha o agente.
A pasta continua no PC, com a configuração e os logs.

## No dia a dia

O ícone perto do relógio mostra como o agente está:

- 🟢 **verde**: funcionando
- 🟡 **amarelo**: iniciando ou sem contato com o servidor
- 🔴 **vermelho**: erro na impressora ou token recusado

Clique com o botão direito no ícone para **Imprimir teste**, **Abrir pasta de logs** ou **Sair**.
Depois de "Sair", a tarefa agendada abre o agente de novo em até 5 minutos.

Os logs ficam em `C:\AgenteImpressao\logs\agente.log`.

> ⚠️ Deixe **um PC só** com agente ligado em cada sistema. Com dois, os cupons se dividem entre eles.

## Configuração (`agente_config.json`)

O instalador cria o arquivo. Veja o modelo em [`agente_config.exemplo.json`](agente_config.exemplo.json).
**O arquivo tem o token e nunca vai para o Git.**

| Campo | O que é |
|---|---|
| `servidor` | Endereço do sistema, ex.: `https://minhaloja.up.railway.app/` |
| `token` | Igual ao `TOKEN_AGENTE` do Railway |
| `tipos` | `[]` imprime tudo; `["cozinha"]` ou `["conta"]` só um tipo |
| `atualizar_automatico` | `true`: baixa sozinho as versões novas (confere 1 vez por dia) |
| `impressora.conexao` | `windows` (USB com driver), `rede` (IP), `serial` (COM) ou `arquivo` (simulação) |
| `impressora.endereco` | Nome **exato** da impressora no Windows (veja com `AgenteImpressao.exe --listar-windows`), IP ou porta COM |

## Comandos do agente

```
AgenteImpressao.exe                  roda com ícone na bandeja
AgenteImpressao.exe --sem-icone      roda mostrando o log na tela
AgenteImpressao.exe --teste          imprime um cupom de teste
AgenteImpressao.exe --listar-windows lista as impressoras do Windows
AgenteImpressao.exe --versao         mostra a versão
```

## Lançar uma versão nova (desenvolvimento)

```
git tag v1.0.1
git push origin v1.0.1
```

O GitHub Actions ([`release.yml`](.github/workflows/release.yml)) gera os dois `.exe` e publica a Release.
Os agentes instalados se atualizam sozinhos em até 24 horas.

Para gerar os `.exe` no seu PC, com Python 3.12:

```
pip install -r requirements.txt
ferramentas\build.bat
```

| Pasta | Conteúdo |
|---|---|
| `agente/` | O agente (`agente_impressao.py`) e a versão (`versao.py`) |
| `instalador/` | O instalador |
| `ferramentas/` | Script de build e gerador do ícone |

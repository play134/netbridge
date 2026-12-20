# netbridge — link cable do PlayStation pela internet

Ponte serial ↔ UDP/TCP para jogar os modos **link cable** do PS1 pela internet: console real ou emulador de cada lado, sem cabo entre eles. Inclui o **matchserver**, um servidor de pareamento que junta dois jogadores do mesmo jogo sem ninguém precisar abrir porta.

```
PS1 A ──serial── netbridge A ══ internet ══ netbridge B ──serial── PS1 B
```

Os jogos precisam da versão com patch, que troca o link original (que só funciona com cabo curto e sem perda) por um driver tolerante a atraso e perda:

| Jogo | Repositório | Fila |
|---|---|---|
| PSX Doom | [play134/PSXDOOM-RE](https://github.com/play134/PSXDOOM-RE/tree/netplay) | `doom` |
| PSX Final Doom | [play134/PSXFINALDOOM-RE](https://github.com/play134/PSXFINALDOOM-RE/tree/netplay) | `finaldoom` |
| Duke Nukem: Total Meltdown | [play134/PSXDUKE3D-NET](https://github.com/play134/PSXDUKE3D-NET) | `duke` / `duke-ds` |
| Twisted Metal III | — | `twistedmetal3` |

O bridge reconhece o jogo pelos próprios pacotes do console e entra na fila certa sozinho.

## Instalação

Python 3.8+ e, para porta serial, o pyserial:

```powershell
pip install -r requirements.txt
```

## Jogar pelo servidor de pareamento

O mesmo comando para todos os jogos:

```powershell
python netbridge.py --serial COM3 --server SERVIDOR:51134
```

Quando o console entra na tela de link, o bridge entra na fila do jogo; o servidor junta com o próximo jogador da mesma fila e repassa os pacotes. O bridge só faz conexões de saída (UDP, ou TCP se a rede bloquear UDP), então não é preciso abrir porta no roteador.

### Console real

- Adaptador USB-serial de **3,3 V** no conector serial do PS1, cabo de 3 fios: PS1 TX → RX, PS1 RX → TX, GND.
- **Baud**: sem `--baud`, o bridge acha a taxa sozinho (115200 / 117647 / 38400). Com adaptador FTDI, `--baud 117647` é a taxa exata do PS1.
- **FTDI**: ajuste o *latency timer* para 1 ms (Gerenciador de Dispositivos → Porta → Avançado). O padrão de 16 ms soma latência.
- `tools/ps1probe.py COM3` testa a fiação só com o PC e o console (Duke com patch no menu principal).

### Emulador (PCSX-Redux)

Em *Configuration → Emulation*, ligue **Enable SIO1 Server**, modo **Raw**, e escolha uma porta. Depois:

```powershell
python netbridge.py --tcp-connect 127.0.0.1:6699 --server SERVIDOR:51134
```

No Twisted Metal III, o envio ao emulador é cadenciado automaticamente:
até 2 bytes por escrita, com intervalo programado de 0,25 ms.
Esta é a cadência conservadora que recuperou a partida com PS1 real.
Isso evita que a fila de recepção do PCSX-Redux descarte quadros completos
e o jogo fique em `Waiting for other console`, mesmo com o servidor pareado.
No Windows, a ponte solicita temporização de 1 ms para esse processo e a
libera ao encerrar. Isso não altera o adaptador USB nem o disco do jogo.
`--pace off` permite desativar essa entrega para diagnóstico.

## Ligação direta, sem servidor

Um lado escuta e o outro aponta para ele (precisa de porta aberta ou de uma VPN como WireGuard/Tailscale):

```powershell
# lado A
python netbridge.py --serial COM3 --udp-bind 0.0.0.0:5099
# lado B
python netbridge.py --serial COM3 --udp-bind 0.0.0.0:5099 --peer IP_DO_A:5099
```

No Twisted Metal III, acrescente `--tm3-role 1` num lado e `--tm3-role 2` no outro: o jogo precisa saber qual console é o 1 e qual é o 2. Pelo servidor isso é automático.

## Rodar o seu próprio matchserver

Só o servidor precisa de IP público e da porta aberta (UDP e, de preferência, TCP):

```bash
python3 matchserver.py --bind [::]:51134
```

- `[::]` atende IPv6 e IPv4 no mesmo socket; `--ipv6-only`, `--no-udp` e `--no-tcp` restringem.
- Rode como usuário comum, nunca como root. Ele não grava nada em disco e não interpreta o tráfego dos jogos.
- Exemplo de serviço systemd em [`deploy/matchserver.service`](deploy/matchserver.service).
- Proteções: registro por cookie (sem IP forjado nem amplificação), token por cliente, limites por IP (IPv6 por `/64`), de mensagens de controle e de repasse. Todos ajustáveis, ver `--help`.

## Como funciona

| Modo | Jogos | O que o bridge faz |
|---|---|---|
| framed | Doom, Final Doom | Entende os quadros `A5 5A tipo len payload crc16`; cada quadro válido vira um datagrama |
| hdlc | Duke, WipEout XL, SF Rush, Twisted Metal III | Quadros `7E … 7E` com CRC; um quadro por datagrama, com redundância (`--redundancy 2`): cada datagrama repete os 2 anteriores, e uma perda é recuperada pelo pacote seguinte |
| descent | Descent | Pacotes terminados em `AA 00` com checksum Fletcher; um por datagrama, com redundância |
| raw | link original sem patch | Túnel dos bytes e das linhas RTS/DTR, só para caminho curto e sem perda (`--raw --game NOME`) |

O modo é detectado pelos primeiros bytes do console. Nada é enviado antes disso.

Opções úteis:

- `--transport auto|udp|tcp`: `auto` (padrão) usa UDP e passa para TCP se o servidor não responder por UDP em 5 s.
- `--ip 4|6`: restringe o tipo de endereço do servidor.
- `--sim-delay MS --sim-jitter MS --sim-loss PCT --sim-dup PCT`: simula uma rede ruim nos datagramas enviados.
- `--stats SEC` e `-v`: contadores e log detalhado.

A lista completa está em `python netbridge.py --help`. O protocolo do Doom está documentado no [NETCODE.md do PSXDOOM-RE](https://github.com/play134/PSXDOOM-RE/blob/netplay/NETCODE.md).

## Testes

`test/` tem um console falso (`nettest`) que roda o mesmo núcleo do netcode do Doom (`psxnet.c`) com uma HAL TCP, simulando um jogo determinístico. Dois consoles conversam por dois bridges, e o teste passa se a simulação sai idêntica nos dois.

```powershell
cd test
gcc -std=c99 -O2 -o nettest nettest.c hal_pc.c psxnet.c -lws2_32     # no Linux, sem -lws2_32
python run_test.py --delay 60 --jitter 30 --loss 10 --loops 3
python run_test.py --server --delay 60 --loss 10 --dup 5             # pelo matchserver
python run_test.py --server --transport udp,tcp                      # um UDP, outro TCP
python test_matchserver.py                                           # regras e proteções do servidor
python test_tm3_role.py                                              # papéis 1/2 do Twisted Metal III
python test_tm3_pace.py                                              # entrega TCP e temporização do TM3
```

Outras ferramentas em `tools/`:

- `linktest_redux.ps1`: duas instâncias do PCSX-Redux jogando Doom pelo bridge, com atraso e perda simulados.
- `netdbg.py`: lê o bloco de depuração do netcode do Doom na RAM do PCSX-Redux (WebServer ligado).
- `ps1probe.py`: teste de fiação PS1 ↔ adaptador USB-serial.

## Créditos

**play134**: netbridge, matchserver e os patches de link. YouTube: [@play134](https://www.youtube.com/@play134).

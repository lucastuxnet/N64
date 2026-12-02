# 2 controles de N64 → ESP32 → PC (emuladores)

```
[Controle N64 #1]──┐                     USB (serial)        ┌─ Gamepad virtual 1
                   ├── ESP32 NodeMCU-32 ───────────────── PC ┤   (Xbox 360 / uinput)
[Controle N64 #2]──┘   (lê o protocolo N64)   n64_bridge.py  └─ Gamepad virtual 2
```

O ESP32 de 30 pinos (WROOM-32/32D/32U) **não tem USB nativo**: a micro-USB passa por um
conversor serial (CP2102 ou CH340). Por isso o firmware lê os controles e manda o estado pela
serial, e o `n64_bridge.py` cria dois gamepads virtuais que qualquer emulador enxerga
(Project64, RMG, simple64, Mupen64Plus, RetroArch).

---

## 1. Material

| Item | Qtd | Observação |
|---|---|---|
| ESP32 NodeMCU-32 30 pinos + shield de bornes | 1 | a da foto serve |
| Controles N64 | 2 | originais ou paralelos |
| Extensões de controle N64 (ou conectores fêmea) | 2 | corte a extensão e use o lado **fêmea**, assim o controle não é modificado |
| Resistor 1 kΩ (aceita 1 k a 4,7 kΩ) | 2 | pull-up da linha de dados (**obrigatório**) |
| Resistor 220 Ω | 2 | opcional: proteção em série na linha de dados |
| Multímetro | 1 | para identificar os fios |
| Cabo micro-USB **de dados** | 1 | cabo só de carga não funciona |

## 2. Identificar os fios do conector

O conector do N64 tem 3 pinos: **GND**, **DADOS** e **3,3 V**. A cor dos fios **muda de
fabricante para fabricante**, então não confie em cor.

1. Corte a extensão e desencape os 3 fios do lado fêmea.
2. Coloque o multímetro em continuidade (bip).
3. Encoste uma ponta em cada furo do conector fêmea e a outra em cada fio, e anote qual furo
   corresponde a qual fio.
4. Pinagem mais citada, **olhando de frente para os furos do conector fêmea (extensão/console)
   com o lado reto para baixo**: esquerda = **3,3 V**, meio = **DADOS**, direita = **GND**.
   Olhando para o **plugue do controle** (lado macho), a ordem fica espelhada.
5. **Confirme:** o pino central é sempre DADOS. Se um controle original for aberto, o fio de
   GND tem continuidade com o plano de terra da placa (as trilhas largas ligadas aos pinos
   de GND dos chips). O que sobrar é 3,3 V.

> ⚠️ Inverter 3,3 V e GND pode danificar o controle. Confira antes de energizar.

## 3. Ligação (com o shield de bornes)

| Sinal | Controle 1 | Controle 2 | Borne do shield |
|---|---|---|---|
| DADOS | fio DADOS | — | **D25** (GPIO25) |
| DADOS | — | fio DADOS | **D26** (GPIO26) |
| 3,3 V | fio 3,3 V | fio 3,3 V | **3V3** |
| GND | fio GND | fio GND | **GND** |
| Pull-up | 1 kΩ entre **D25** e **3V3** | 1 kΩ entre **D26** e **3V3** | — |

```
   3V3 ────────┬──────────────┬──────────────── 3,3 V dos dois controles
               │              │
             [1kΩ]          [1kΩ]
               │              │
   D25 ────────┴──[220Ω]*─────┼──────────────── DADOS controle 1
                              │
   D26 ───────────────────────┴──[220Ω]*─────── DADOS controle 2

   GND ──────────────────────────────────────── GND dos dois controles

 * 220 Ω em série é opcional (proteção). O pull-up fica do lado do ESP32.
```

Passo a passo:

1. **Desligue** o USB do ESP32.
2. No shield, prenda os dois fios **GND** dos controles no borne **GND**.
3. Prenda os dois fios **3,3 V** no borne **3V3**. **Nunca use VIN/5V**: o controle de N64
   é 3,3 V.
4. Prenda o DADOS do controle 1 em **D25** e o DADOS do controle 2 em **D26**.
5. Coloque um resistor de **1 kΩ entre D25 e 3V3** e outro **entre D26 e 3V3** (dá para
   prender as pernas do resistor nos próprios bornes).
6. Revise tudo com o multímetro: não pode haver continuidade entre 3V3 e GND.
7. Ligue o USB. O **LED azul** da placa acende quando pelo menos um controle é detectado.

**Por que GPIO25/26?** Eles evitam os pinos de *strapping* (0, 2, 5, 12, 15), os pinos só de
entrada (34–39) e os pinos da flash (6–11). Se quiser trocar, edite `PIN_P1`/`PIN_P2` no
firmware (use GPIOs abaixo de 32).

**Consumo:** dois controles sem acessório consomem pouco. Rumble Pak e Controller Pak **não
são suportados** por este firmware.

## 4. Gravar o firmware

1. Instale a Arduino IDE 2.x.
2. Em *Preferências → URLs adicionais*, adicione:
   `https://espressif.github.io/arduino-esp32/package_esp32_index.json`
3. *Gerenciador de Placas* → instale **esp32 by Espressif Systems** (2.x ou 3.x).
4. Instale o driver do conversor USB da sua placa, se o PC não reconhecer:
   **CP210x** (Silicon Labs) ou **CH340** (WCH). No Linux os dois já vêm no kernel.
5. Abra `firmware/n64_dual_esp32/n64_dual_esp32.ino`.
6. Placa: **ESP32 Dev Module**, CPU Frequency **240 MHz**, porta COM correta.
7. **Teste primeiro:** mude `#define DEBUG_TEXT 0` para `1`, grave, abra o Monitor Serial a
   **115200** e aperte os botões. Deve aparecer algo como:
   `P1: A Z X=  12 Y= -40   P2: --- desconectado ---`
8. Volte `DEBUG_TEXT` para **0** e grave de novo. **Feche o Monitor Serial** (só um programa
   pode usar a porta por vez).

> Se a gravação não começar ("Connecting......"), segure o botão **BOOT** da placa até
> começar a escrever.

## 5. Ponte no PC

Requer Python 3.9+.

### Windows
```bat
cd pc
pip install -r requirements.txt
python n64_bridge.py --list      :: descobre a porta (ex.: COM5)
python n64_bridge.py --port COM5
```
O `pip install vgamepad` abre o instalador do **ViGEmBus** (driver de controle virtual).
Aceite e, se pedir, reinicie. Dois "Xbox 360 Controller" vão aparecer em `joy.cpl`.

### Linux
```bash
cd pc
pip install -r requirements.txt
sudo usermod -aG dialout $USER                 # acesso à /dev/ttyUSB0 (refaça o login)
echo 'KERNEL=="uinput", MODE="0660", GROUP="input", OPTIONS+="static_node=uinput"' \
  | sudo tee /etc/udev/rules.d/99-uinput.rules
sudo usermod -aG input $USER
sudo modprobe uinput && sudo udevadm control --reload && sudo udevadm trigger
python3 n64_bridge.py --port /dev/ttyUSB0
```
Teste com `evtest` ou `jstest-gtk`: aparecem "N64 Controller 1 (ESP32)" e "... 2".

### Testar sem criar gamepads
```
python n64_bridge.py --monitor
```

### Opções
| Opção | Padrão | Função |
|---|---|---|
| `--range` | 80 | quanto do analógico N64 conta como 100%. Controles gastos: 65–70 |
| `--deadzone` | 4 | zona morta do analógico |

## 6. Mapeamento e emuladores

| N64 | Windows (Xbox 360) | Linux (evdev) |
|---|---|---|
| A | A | BTN_SOUTH |
| B | X | BTN_WEST |
| Z | Gatilho esquerdo (LT) | BTN_TL2 |
| L / R | LB / RB | BTN_TL / BTN_TR |
| Start | Start | BTN_START |
| D-pad | D-pad | HAT0 |
| Analógico | Analógico esquerdo | ABS_X / ABS_Y |
| C ↑ ↓ ← → | Analógico direito | ABS_RX / ABS_RY |

Esse mapeamento casa com o padrão do **RetroArch (Mupen64Plus-Next / ParaLLEl)**, que deve
funcionar sem configurar nada. No **Project64, RMG, simple64**: abra a configuração de
controle do Jogador 1 e 2, escolha o gamepad virtual correspondente e mapeie cada botão
apertando no controle real.

Dica: o analógico do N64 calibra o centro ao ligar. Se ficar "puxando", solte o analógico e
aperte **L + R + Start** para recentralizar.

## 7. Problemas comuns

| Sintoma | Causa provável |
|---|---|
| Sempre "desconectado" | sem pull-up, DADOS no pino errado, GND/3V3 trocados |
| Botões aleatórios / piscando | pull-up ausente ou fraco, fio muito longo (use < 2 m) |
| Ponte diz "sem dados do ESP32" | `DEBUG_TEXT` ainda em 1, Monitor Serial aberto, porta errada |
| Analógico não chega no máximo | diminua `--range` (ex.: 70) |
| Windows não cria os controles | ViGEmBus não instalado (reinstale o `vgamepad`) |
| Linux: `Permission denied` em uinput | regra do udev / grupo `input` (refaça o login) |

## 8. Como funciona (resumo técnico)

- O protocolo N64 usa um único fio open-drain a ~250 kbit/s. Cada bit dura 4 µs: "1" é 1 µs
  baixo e 3 µs alto, "0" é 3 µs baixo e 1 µs alto.
- O firmware faz bit-banging com o contador de ciclos da CPU (240 ciclos por µs), rodando da
  IRAM dentro de uma seção crítica. Como Wi-Fi e Bluetooth não são iniciados, não há jitter de
  rádio.
- Os controles são lidos em sequência (comando `0x01`, 32 bits de resposta, ~170 µs cada) a
  ~250 Hz. Um controle recém-conectado é identificado com o comando `0x00`.
- Quadro serial de 13 bytes: `A5 5A | st1 b0 b1 x y | st2 b0 b1 x y | XOR`.

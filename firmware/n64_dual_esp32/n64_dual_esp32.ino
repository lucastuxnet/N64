/*
 * n64_dual_esp32.ino
 * -----------------------------------------------------------------------------
 * Lê DOIS controles de Nintendo 64 ao mesmo tempo em um ESP32 clássico
 * (NodeMCU-32 / ESP32-WROOM-32, 32D, 32U — placa de 30 pinos) e envia o estado
 * pela USB-Serial para o PC. No PC, o script pc/n64_bridge.py transforma isso em
 * dois gamepads virtuais (Xbox 360 no Windows / uinput no Linux).
 *
 * Protocolo N64 (linha única, bidirecional, open-drain, 3,3 V):
 *   bit "0" = 3 µs em nível baixo + 1 µs alto
 *   bit "1" = 1 µs em nível baixo + 3 µs alto
 *   Console envia comando (MSB primeiro) + stop bit; controle responde.
 *   0x00 -> identificação (3 bytes)   0x01 -> estado (4 bytes)
 *
 * Temporização: bit-banging com o contador de ciclos da CPU (240 MHz) dentro de
 * uma seção crítica (interrupções desligadas por ~170 µs por leitura).
 * Wi-Fi e Bluetooth NÃO são iniciados, então não há jitter de rádio.
 *
 * Escrito para Arduino-ESP32 core 2.x e 3.x (usa só APIs estáveis do ESP-IDF).
 * Placa na IDE: "ESP32 Dev Module", CPU 240 MHz.
 * -----------------------------------------------------------------------------
 */
#include <Arduino.h>
#include "driver/gpio.h"
#include "soc/gpio_reg.h"

// ============================ CONFIGURAÇÃO ===================================
static const gpio_num_t PIN_P1 = GPIO_NUM_25;  // Dados do controle 1 (D25)
static const gpio_num_t PIN_P2 = GPIO_NUM_26;  // Dados do controle 2 (D26)
static const int        PIN_LED = 2;           // LED azul da placa (GPIO2)

static const uint32_t SERIAL_BAUD      = 115200;
static const uint32_t POLL_INTERVAL_US = 4000;  // ~250 leituras/s por controle

// 1 = imprime texto legível no Monitor Serial (para testar a ligação).
// 0 = modo binário, usado pelo n64_bridge.py. Volte para 0 antes de jogar!
#define DEBUG_TEXT 0
// ============================================================================

#define REG32(addr) (*(volatile uint32_t *)(addr))

struct N64Port {
  gpio_num_t pin;
  uint32_t   mask;
  bool       connected;
  uint8_t    failCount;
  uint8_t    data[4];   // [botões A..DR] [Reset,-,L,R,CU..CR] [X] [Y]
};

static N64Port ports[2] = {
  { PIN_P1, 1UL << PIN_P1, false, 0, {0, 0, 0, 0} },
  { PIN_P2, 1UL << PIN_P2, false, 0, {0, 0, 0, 0} },
};

static uint32_t CYC_US = 240;  // ciclos de CPU por microssegundo
static portMUX_TYPE n64Mux = portMUX_INITIALIZER_UNLOCKED;

// ---------------------- primitivas de baixo nível (IRAM) ---------------------
static inline uint32_t IRAM_ATTR ccount() {
  uint32_t c;
  __asm__ __volatile__("rsr %0, ccount" : "=a"(c));
  return c;
}
static inline void IRAM_ATTR waitUntil(uint32_t t) {
  while ((int32_t)(ccount() - t) < 0) { }
}
static inline bool IRAM_ATTR expired(uint32_t deadline) {
  return (int32_t)(ccount() - deadline) > 0;
}
// Open-drain: escrever 0 puxa a linha para GND; escrever 1 solta (pull-up sobe).
static inline void IRAM_ATTR lineLow(uint32_t m)     { REG32(GPIO_OUT_W1TC_REG) = m; }
static inline void IRAM_ATTR lineRelease(uint32_t m) { REG32(GPIO_OUT_W1TS_REG) = m; }
static inline bool IRAM_ATTR lineHigh(uint32_t m)    { return REG32(GPIO_IN_REG) & m; }

/*
 * Envia txLen bytes + stop bit e recebe até rxBits bits.
 * Retorna quantos bits foram recebidos (rxBits = sucesso).
 * Deve rodar com interrupções desligadas.
 */
static int IRAM_ATTR n64TransferRaw(uint32_t m, const uint8_t *tx, int txLen,
                                    uint8_t *rx, int rxBits) {
  const uint32_t us = CYC_US;
  for (int i = 0; i < (rxBits + 7) / 8; i++) rx[i] = 0;

  // ---- transmissão ----
  uint32_t t = ccount();
  for (int i = 0; i < txLen; i++) {
    for (int b = 7; b >= 0; b--) {
      const bool one = (tx[i] >> b) & 1;
      lineLow(m);
      waitUntil(t + (one ? 1 : 3) * us);
      lineRelease(m);
      waitUntil(t + 4 * us);
      t += 4 * us;
    }
  }
  // stop bit do console: 1 µs baixo
  lineLow(m);
  waitUntil(t + us);
  lineRelease(m);

  // espera a linha realmente subir (tempo de subida do pull-up)
  uint32_t deadline = ccount() + 5 * us;
  while (!lineHigh(m)) {
    if (expired(deadline)) return 0;  // linha presa em baixo: curto ou sem pull-up
  }

  // ---- recepção ----
  deadline = ccount() + 150 * us;  // controle começa a responder em ~2-4 µs
  int got;
  for (got = 0; got < rxBits; got++) {
    while (lineHigh(m)) {                    // aguarda borda de descida
      if (expired(deadline)) return got;
    }
    const uint32_t fall = ccount();
    waitUntil(fall + 2 * us);                // amostra no meio do bit
    if (lineHigh(m)) rx[got >> 3] |= (uint8_t)(0x80 >> (got & 7));
    deadline = fall + 6 * us;
    while (!lineHigh(m)) {                   // aguarda voltar a alto
      if (expired(deadline)) return got;
    }
    deadline = ccount() + 8 * us;            // próximo bit vem em seguida
  }
  return got;
}

static int n64Transfer(uint32_t m, const uint8_t *tx, int txLen, uint8_t *rx, int rxBits) {
  portENTER_CRITICAL(&n64Mux);
  const int r = n64TransferRaw(m, tx, txLen, rx, rxBits);
  portEXIT_CRITICAL(&n64Mux);
  return r;
}

// ------------------------------ lógica de leitura ----------------------------
static void setupPin(gpio_num_t pin) {
  gpio_reset_pin(pin);
  gpio_set_direction(pin, GPIO_MODE_INPUT_OUTPUT_OD);
  gpio_set_pull_mode(pin, GPIO_PULLUP_ONLY);  // reforço; o pull-up EXTERNO é obrigatório
  gpio_set_level(pin, 1);                     // linha solta (alto)
}

static void pollPort(N64Port &p) {
  if (!p.connected) {
    // Identificação: controle padrão responde 0x05 0x00 <status>
    const uint8_t cmd = 0x00;
    uint8_t id[3];
    if (n64Transfer(p.mask, &cmd, 1, id, 24) != 24) {
      memset(p.data, 0, sizeof(p.data));
      return;
    }
    p.connected = true;
    p.failCount = 0;
    delayMicroseconds(200);
  }

  const uint8_t cmd = 0x01;
  uint8_t rx[4];
  if (n64Transfer(p.mask, &cmd, 1, rx, 32) == 32) {
    memcpy(p.data, rx, 4);
    p.failCount = 0;
  } else if (++p.failCount >= 3) {  // 3 falhas seguidas = desconectado
    p.connected = false;
    memset(p.data, 0, sizeof(p.data));
  }
}

#if DEBUG_TEXT
static void printPort(int idx, const N64Port &p) {
  if (!p.connected) { Serial.printf("P%d: --- desconectado ---   ", idx + 1); return; }
  const uint8_t b0 = p.data[0], b1 = p.data[1];
  Serial.printf("P%d: %s%s%s%s%s%s%s%s%s%s%s%s%s%s X=%4d Y=%4d   ", idx + 1,
                (b0 & 0x80) ? "A " : "", (b0 & 0x40) ? "B " : "", (b0 & 0x20) ? "Z " : "",
                (b0 & 0x10) ? "St " : "", (b0 & 0x08) ? "Du " : "", (b0 & 0x04) ? "Dd " : "",
                (b0 & 0x02) ? "Dl " : "", (b0 & 0x01) ? "Dr " : "", (b1 & 0x20) ? "L " : "",
                (b1 & 0x10) ? "R " : "", (b1 & 0x08) ? "Cu " : "", (b1 & 0x04) ? "Cd " : "",
                (b1 & 0x02) ? "Cl " : "", (b1 & 0x01) ? "Cr " : "",
                (int8_t)p.data[2], (int8_t)p.data[3]);
}
#else
// Quadro binário (13 bytes):
//   A5 5A | st1 b0 b1 x y | st2 b0 b1 x y | xor(bytes 2..11)
static void sendFrame() {
  uint8_t f[13];
  f[0] = 0xA5;
  f[1] = 0x5A;
  for (int i = 0; i < 2; i++) {
    f[2 + i * 5] = ports[i].connected ? 1 : 0;
    memcpy(&f[3 + i * 5], ports[i].data, 4);
  }
  uint8_t x = 0;
  for (int i = 2; i < 12; i++) x ^= f[i];
  f[12] = x;
  Serial.write(f, sizeof(f));
}
#endif

void setup() {
  Serial.begin(SERIAL_BAUD);
  CYC_US = getCpuFrequencyMhz();  // 240 na configuração padrão
  pinMode(PIN_LED, OUTPUT);
  setupPin(PIN_P1);
  setupPin(PIN_P2);
  delay(50);  // deixa os controles energizarem
#if DEBUG_TEXT
  Serial.printf("\nN64 x2 -> ESP32 | CPU %lu MHz | P1=GPIO%d P2=GPIO%d\n",
                (unsigned long)CYC_US, (int)PIN_P1, (int)PIN_P2);
#endif
}

void loop() {
  static uint32_t next = micros();
#if DEBUG_TEXT
  static uint32_t lastPrint = 0;
#endif

  pollPort(ports[0]);
  delayMicroseconds(50);
  pollPort(ports[1]);

  digitalWrite(PIN_LED, (ports[0].connected || ports[1].connected) ? HIGH : LOW);

#if DEBUG_TEXT
  if (millis() - lastPrint >= 100) {
    lastPrint = millis();
    printPort(0, ports[0]);
    printPort(1, ports[1]);
    Serial.println();
  }
#else
  sendFrame();
#endif

  next += POLL_INTERVAL_US;
  int32_t wait = (int32_t)(next - micros());
  if (wait > 0) {
    delayMicroseconds(wait);
  } else {
    next = micros();  // atrasou; ressincroniza
  }
}

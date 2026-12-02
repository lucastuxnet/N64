#!/usr/bin/env python3
"""
n64_bridge.py — Ponte ESP32 -> 2 gamepads virtuais para emuladores.

Lê os quadros binários enviados pelo firmware n64_dual_esp32.ino via USB-Serial
e cria dois controles virtuais:
  * Windows: 2x Xbox 360 (ViGEmBus + vgamepad)
  * Linux:   2x dispositivos uinput (python-evdev)

Uso:
  python n64_bridge.py                 # detecta a porta automaticamente
  python n64_bridge.py --port COM5     # Windows
  python n64_bridge.py --port /dev/ttyUSB0
  python n64_bridge.py --monitor       # só mostra os botões, sem criar gamepads
  python n64_bridge.py --list          # lista portas seriais
"""
from __future__ import annotations

import argparse
import platform
import sys
import time
from dataclasses import dataclass

import serial
from serial.tools import list_ports

BAUD = 115200
HEADER = b"\xA5\x5A"
FRAME_LEN = 13

# VIDs dos conversores USB-serial mais comuns em placas ESP32
KNOWN_VIDS = {0x10C4: "CP210x", 0x1A86: "CH340", 0x0403: "FTDI"}


# --------------------------------------------------------------------------- #
#  Decodificação do estado N64
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class N64State:
    a: bool = False
    b: bool = False
    z: bool = False
    start: bool = False
    du: bool = False
    dd: bool = False
    dl: bool = False
    dr: bool = False
    l: bool = False
    r: bool = False
    cu: bool = False
    cd: bool = False
    cl: bool = False
    cr: bool = False
    x: int = 0  # -128..127, positivo = direita
    y: int = 0  # -128..127, positivo = cima

    @staticmethod
    def from_bytes(b0: int, b1: int, bx: int, by: int) -> "N64State":
        def bit(v: int, n: int) -> bool:
            return bool((v >> n) & 1)

        def s8(v: int) -> int:
            return v - 256 if v > 127 else v

        return N64State(
            a=bit(b0, 7), b=bit(b0, 6), z=bit(b0, 5), start=bit(b0, 4),
            du=bit(b0, 3), dd=bit(b0, 2), dl=bit(b0, 1), dr=bit(b0, 0),
            l=bit(b1, 5), r=bit(b1, 4),
            cu=bit(b1, 3), cd=bit(b1, 2), cl=bit(b1, 1), cr=bit(b1, 0),
            x=s8(bx), y=s8(by),
        )

    def pressed(self) -> str:
        names = ["a", "b", "z", "start", "du", "dd", "dl", "dr",
                 "l", "r", "cu", "cd", "cl", "cr"]
        return " ".join(n.upper() for n in names if getattr(self, n))


NEUTRAL = N64State()


def scale_axis(v: int, full_range: int, deadzone: int) -> int:
    """Converte -128..127 do N64 para -32768..32767 (com zona morta)."""
    if abs(v) <= deadzone:
        return 0
    sign = 1 if v > 0 else -1
    mag = (abs(v) - deadzone) / max(1, full_range - deadzone)
    return int(sign * min(1.0, mag) * 32767)


# --------------------------------------------------------------------------- #
#  Leitura dos quadros seriais
# --------------------------------------------------------------------------- #
class FrameReader:
    def __init__(self, ser: serial.Serial):
        self.ser = ser
        self.buf = bytearray()
        self.bad = 0

    def read_latest(self):
        """Retorna (estado1, estado2) do quadro válido mais recente, ou None."""
        data = self.ser.read(max(1, self.ser.in_waiting))
        if data:
            self.buf += data
        latest = None
        while True:
            i = self.buf.find(HEADER)
            if i < 0:
                del self.buf[:-1]  # guarda 1 byte (pode ser metade do cabeçalho)
                break
            if len(self.buf) - i < FRAME_LEN:
                del self.buf[:i]
                break
            f = self.buf[i:i + FRAME_LEN]
            chk = 0
            for c in f[2:12]:
                chk ^= c
            if chk != f[12]:
                self.bad += 1
                del self.buf[:i + 1]  # quadro corrompido: procura o próximo cabeçalho
                continue
            states = []
            for p in range(2):
                o = 2 + p * 5
                if f[o]:
                    states.append(N64State.from_bytes(f[o + 1], f[o + 2], f[o + 3], f[o + 4]))
                else:
                    states.append(None)  # desconectado
            latest = tuple(states)
            del self.buf[:i + FRAME_LEN]
        return latest


# --------------------------------------------------------------------------- #
#  Backends de gamepad virtual
# --------------------------------------------------------------------------- #
class WindowsBackend:
    """2x Xbox 360 via ViGEmBus."""

    def __init__(self, cfg):
        import vgamepad as vg  # pip install vgamepad (instala o ViGEmBus)
        self.vg = vg
        self.cfg = cfg
        self.pads = [vg.VX360Gamepad() for _ in range(2)]
        B = vg.XUSB_BUTTON
        self.map = {
            "a": B.XUSB_GAMEPAD_A,
            "b": B.XUSB_GAMEPAD_X,
            "start": B.XUSB_GAMEPAD_START,
            "l": B.XUSB_GAMEPAD_LEFT_SHOULDER,
            "r": B.XUSB_GAMEPAD_RIGHT_SHOULDER,
            "du": B.XUSB_GAMEPAD_DPAD_UP,
            "dd": B.XUSB_GAMEPAD_DPAD_DOWN,
            "dl": B.XUSB_GAMEPAD_DPAD_LEFT,
            "dr": B.XUSB_GAMEPAD_DPAD_RIGHT,
        }

    def apply(self, idx: int, s: N64State):
        pad = self.pads[idx]
        pad.reset()
        for name, btn in self.map.items():
            if getattr(s, name):
                pad.press_button(button=btn)
        pad.left_trigger(value=255 if s.z else 0)
        pad.left_joystick(
            x_value=scale_axis(s.x, self.cfg.range, self.cfg.deadzone),
            y_value=scale_axis(s.y, self.cfg.range, self.cfg.deadzone),
        )
        # Botões C no analógico direito (padrão do RetroArch / Mupen64Plus)
        rx = (32767 if s.cr else 0) - (32767 if s.cl else 0)
        ry = (32767 if s.cu else 0) - (32767 if s.cd else 0)
        pad.right_joystick(x_value=max(-32768, rx), y_value=max(-32768, ry))
        pad.update()

    def close(self):
        for p in self.pads:
            p.reset()
            p.update()


class LinuxBackend:
    """2x dispositivos uinput (aparecem como joysticks para SDL/RetroArch)."""

    def __init__(self, cfg):
        from evdev import AbsInfo, UInput, ecodes as e  # pip install evdev
        self.e = e
        self.cfg = cfg
        axis = AbsInfo(value=0, min=-32768, max=32767, fuzz=0, flat=0, resolution=0)
        hat = AbsInfo(value=0, min=-1, max=1, fuzz=0, flat=0, resolution=0)
        self.btn_map = {
            "a": e.BTN_SOUTH,
            "b": e.BTN_WEST,
            "z": e.BTN_TL2,
            "start": e.BTN_START,
            "l": e.BTN_TL,
            "r": e.BTN_TR,
        }
        caps = {
            e.EV_KEY: list(self.btn_map.values()),
            e.EV_ABS: [
                (e.ABS_X, axis), (e.ABS_Y, axis),
                (e.ABS_RX, axis), (e.ABS_RY, axis),
                (e.ABS_HAT0X, hat), (e.ABS_HAT0Y, hat),
            ],
        }
        self.devs = [
            UInput(caps, name=f"N64 Controller {i + 1} (ESP32)",
                   vendor=0x1209, product=0x6400 + i, version=1)
            for i in range(2)
        ]

    def apply(self, idx: int, s: N64State):
        e, ui = self.e, self.devs[idx]
        for name, code in self.btn_map.items():
            ui.write(e.EV_KEY, code, int(getattr(s, name)))
        # No evdev o eixo Y positivo é "para baixo": inverte
        ui.write(e.EV_ABS, e.ABS_X, scale_axis(s.x, self.cfg.range, self.cfg.deadzone))
        ui.write(e.EV_ABS, e.ABS_Y, -scale_axis(s.y, self.cfg.range, self.cfg.deadzone))
        ui.write(e.EV_ABS, e.ABS_RX, (32767 if s.cr else 0) - (32767 if s.cl else 0))
        ui.write(e.EV_ABS, e.ABS_RY, (32767 if s.cd else 0) - (32767 if s.cu else 0))
        ui.write(e.EV_ABS, e.ABS_HAT0X, int(s.dr) - int(s.dl))
        ui.write(e.EV_ABS, e.ABS_HAT0Y, int(s.dd) - int(s.du))
        ui.syn()

    def close(self):
        for i in range(2):
            self.apply(i, NEUTRAL)
            self.devs[i].close()


class MonitorBackend:
    """Só imprime o estado (para testar a ligação sem driver)."""

    def __init__(self, cfg):
        self.last = [None, None]

    def apply(self, idx: int, s: N64State):
        pass

    def show(self, states):
        line = []
        for i, s in enumerate(states):
            if s is None:
                line.append(f"P{i + 1}: [desconectado]".ljust(48))
            else:
                line.append(f"P{i + 1}: X={s.x:4d} Y={s.y:4d} {s.pressed()}".ljust(48))
        print("\r" + " | ".join(line), end="", flush=True)

    def close(self):
        print()


def make_backend(cfg):
    if cfg.monitor:
        return MonitorBackend(cfg)
    system = platform.system()
    if system == "Windows":
        return WindowsBackend(cfg)
    if system == "Linux":
        return LinuxBackend(cfg)
    sys.exit(f"Sistema '{system}' não suportado (use Windows ou Linux, ou --monitor).")


# --------------------------------------------------------------------------- #
#  Porta serial
# --------------------------------------------------------------------------- #
def find_port() -> str | None:
    for p in list_ports.comports():
        if p.vid in KNOWN_VIDS:
            return p.device
    return None


def list_all():
    ports = list(list_ports.comports())
    if not ports:
        print("Nenhuma porta serial encontrada.")
    for p in ports:
        chip = KNOWN_VIDS.get(p.vid, "")
        print(f"{p.device:15} {chip:8} {p.description}")


def open_serial(port: str) -> serial.Serial:
    ser = serial.Serial(port, BAUD, timeout=0.01)
    time.sleep(1.5)  # abrir a porta reinicia o ESP32 (DTR/RTS); aguarda o boot
    ser.reset_input_buffer()
    return ser


# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser(description="ESP32 + 2 controles N64 -> gamepads virtuais")
    ap.add_argument("--port", help="porta serial (ex.: COM5, /dev/ttyUSB0)")
    ap.add_argument("--list", action="store_true", help="lista as portas seriais e sai")
    ap.add_argument("--monitor", action="store_true", help="só mostra o estado, sem gamepads")
    ap.add_argument("--range", type=int, default=80,
                    help="deflexão máxima do analógico N64 considerada 100%% (padrão 80)")
    ap.add_argument("--deadzone", type=int, default=4, help="zona morta do analógico (padrão 4)")
    cfg = ap.parse_args()

    if cfg.list:
        list_all()
        return

    port = cfg.port or find_port()
    if not port:
        list_all()
        sys.exit("\nNão achei o ESP32 automaticamente. Use --port.")

    backend = make_backend(cfg)
    print(f"Usando {port} @ {BAUD}. Ctrl+C para sair.")

    last = [None, None]
    connected = [False, False]
    try:
        while True:
            ser = None
            try:
                ser = open_serial(port)
                reader = FrameReader(ser)
                last_frame = time.monotonic()
                while True:
                    states = reader.read_latest()
                    now = time.monotonic()
                    if states is None:
                        if now - last_frame > 1.0:
                            raise serial.SerialException(
                                "sem dados do ESP32 (DEBUG_TEXT está em 1? firmware gravado?)")
                        continue
                    last_frame = now
                    if isinstance(backend, MonitorBackend):
                        backend.show(states)
                    for i, s in enumerate(states):
                        is_conn = s is not None
                        if is_conn != connected[i]:
                            connected[i] = is_conn
                            if not isinstance(backend, MonitorBackend):
                                print(f"Controle {i + 1}: {'conectado' if is_conn else 'desconectado'}")
                        s = s or NEUTRAL
                        if s != last[i]:
                            backend.apply(i, s)
                            last[i] = s
            except serial.SerialException as exc:
                print(f"\nSerial: {exc}. Tentando de novo em 2 s...")
                if ser is not None:
                    try:
                        ser.close()
                    except Exception:
                        pass
                for i in range(2):
                    backend.apply(i, NEUTRAL)
                    last[i] = NEUTRAL
                time.sleep(2)
    except KeyboardInterrupt:
        pass
    finally:
        backend.close()


if __name__ == "__main__":
    main()

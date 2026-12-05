#!/usr/bin/env python3
"""
5G Rover Backend — Raspberry Pi 5
─────────────────────────────────────────────
Combines:
  • WebSocket server  (telemetry out, control in)
  • GCC bitrate controller (Kalman-filtered RTT → adaptive bitrate)
  • UDP IPC to video_engine
  • GPIO motor control via Cytron MDD20A (gpiozero + lgpio)
  • Black Guard IPC Listener (Safety Auto-Stop)
"""

import asyncio
import websockets
import json
import socket

# ── gpiozero / lgpio (RPi 5 motor control) ───────────────────────────────────
from gpiozero import PWMOutputDevice, DigitalOutputDevice
from gpiozero.pins.lgpio import LGPIOFactory
from gpiozero import Device

Device.pin_factory = LGPIOFactory()

# ── PIN CONFIGURATION (Cytron MDD20A) ────────────────────────────────────────
LEFT_DIR_PIN  = 20
LEFT_PWM_PIN  = 26
RIGHT_DIR_PIN = 16
RIGHT_PWM_PIN = 19

# ── MOTOR TUNING ──────────────────────────────────────────────────────────────
DEFAULT_SPEED = 0.70
PWM_FREQUENCY = 1000        # Hz


# ── GCC / BITRATE CONSTANTS ───────────────────────────────────────────────────
MIN_BITRATE_KBPS  = 1000
MAX_BITRATE_KBPS  = 20000
STARTING_BITRATE  = 10000
ADDITIVE_INCREASE = 1000
MULTIPLICATIVE_DECREASE = 0.8

# ── UDP IPC (to video_engine) ─────────────────────────────────────────────────
UDP_IP   = "127.0.0.1"
UDP_PORT = 8082
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)


# ─────────────────────────────────────────────────────────────────────────────
# MOTOR CLASS
# ─────────────────────────────────────────────────────────────────────────────
class Motor:
    """Single motor channel: one DIR pin + one PWM pin (Cytron MDD20A)."""

    def __init__(self, dir_pin: int, pwm_pin: int, pwm_freq: int = PWM_FREQUENCY):
        self._dir = DigitalOutputDevice(dir_pin)
        self._pwm = PWMOutputDevice(pwm_pin, frequency=pwm_freq, initial_value=0)

    def forward(self, speed: float = DEFAULT_SPEED):
        self._dir.off()          # LOW  = forward
        self._pwm.value = speed

    def backward(self, speed: float = DEFAULT_SPEED):
        self._dir.on()           # HIGH = backward
        self._pwm.value = speed

    def stop(self):
        self._pwm.value = 0

    def close(self):
        self.stop()
        self._pwm.close()
        self._dir.close()


# ── Instantiate motors once at module level (shared across connections) ───────
left_motor  = Motor(LEFT_DIR_PIN,  LEFT_PWM_PIN)
right_motor = Motor(RIGHT_DIR_PIN, RIGHT_PWM_PIN)


# ─────────────────────────────────────────────────────────────────────────────
# MOTOR COMMAND DISPATCHER
# ─────────────────────────────────────────────────────────────────────────────
def apply_motor_command(command: dict):
    """
    Map a control command dict → GPIO motor actions.

    Expected keys:
      command["motor"]  : str  — one of forward / backward / left / right / stop
      command["speed"]  : float (optional, 0.0–1.0) — overrides DEFAULT_SPEED
    """
    direction = str(command.get("motor", "stop")).lower().strip()
    speed = float(command.get("speed", DEFAULT_SPEED))
    speed = max(0.0, min(1.0, speed))   # clamp to valid range

    if direction == "forward":
        left_motor.forward(speed)
        right_motor.forward(speed)
        action_label = f"▶▶  FORWARD  @ {int(speed*100)}%"

    elif direction == "backward":
        left_motor.backward(speed)
        right_motor.backward(speed)
        action_label = f"◀◀  BACKWARD @ {int(speed*100)}%"

    elif direction in ("left", "pivot_left"):
        # Pivot: left wheel backward, right wheel forward
        left_motor.backward(speed)
        right_motor.forward(speed)
        action_label = f"↺   PIVOT LEFT  @ {int(speed*100)}%"

    elif direction in ("right", "pivot_right"):
        # Pivot: left wheel forward, right wheel backward
        left_motor.forward(speed)
        right_motor.backward(speed)
        action_label = f"↻   PIVOT RIGHT @ {int(speed*100)}%"

    else:   # "stop" or anything unrecognised
        left_motor.stop()
        right_motor.stop()
        action_label = "■   STOP"

    print(f"🚀 ZERO-LAG TCP CONTROL RECEIVED: {direction.upper():<12} → GPIO: {action_label}")


# ─────────────────────────────────────────────────────────────────────────────
# BLACK GUARD IPC PROTOCOL
# ─────────────────────────────────────────────────────────────────────────────
class BlackGuardProtocol(asyncio.DatagramProtocol):
    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        msg = data.decode().strip()
        if msg == "BLACK_STOP":
            print("\n[🚨 BLACK GUARD] Huge black object detected! EMERGENCY STOP triggered!")
            left_motor.stop()
            right_motor.stop()


# ─────────────────────────────────────────────────────────────────────────────
# KALMAN FILTER + GCC
# ─────────────────────────────────────────────────────────────────────────────
class KalmanFilter1D:
    def __init__(self, process_noise, measurement_noise, estimated_error, initial_value):
        self.q = process_noise
        self.r = measurement_noise
        self.p = estimated_error
        self.x = initial_value

    def update(self, measurement):
        self.p = self.p + self.q
        kalman_gain = self.p / (self.p + self.r)
        self.x = self.x + kalman_gain * (measurement - self.x)
        self.p = (1 - kalman_gain) * self.p
        return self.x

# Tuned for Private 5G (lower measurement noise for cleaner signal)
latency_filter = KalmanFilter1D(
    process_noise=0.1, measurement_noise=3.0,
    estimated_error=1.0, initial_value=12.0
)

class DelayBasedGCC:
    def __init__(self):
        self.state = "NORMAL"
        self.overuse_threshold  =  14.0   # Tuned tight to protect TCP control channel
        self.underuse_threshold = -8.0
        self.previous_rtt = 120.0

    def evaluate_trend(self, current_rtt):
        delay_gradient = current_rtt - self.previous_rtt
        self.previous_rtt = current_rtt
        if delay_gradient > self.overuse_threshold:
            self.state = "OVERUSE"
        elif delay_gradient < self.underuse_threshold:
            self.state = "UNDERUSE"
        else:
            self.state = "NORMAL"
        return self.state, delay_gradient

gcc_controller = DelayBasedGCC()
rover_state    = {"bitrate": STARTING_BITRATE}


# ─────────────────────────────────────────────────────────────────────────────
# TELEMETRY LOOP
# ─────────────────────────────────────────────────────────────────────────────
async def telemetry_loop(websocket):
    client_ip = websocket.remote_address[0]
    print(f"\n[*] Initiating live 5G ICMP tracking to Tailscale Operator IP: {client_ip}")

    while True:
        try:
            proc = await asyncio.create_subprocess_exec(
                'ping', '-c', '1', '-W', '1', client_ip,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await proc.communicate()
            output = stdout.decode()

            if "time=" in output:
                raw_ping = float(output.split("time=")[1].split(" ")[0])
            else:
                raw_ping = 150.0    # packet dropped / timeout penalty
        except Exception:
            raw_ping = 150.0

        filtered_rtt = latency_filter.update(raw_ping)
        gcc_state, gradient = gcc_controller.evaluate_trend(filtered_rtt)

        if gcc_state == "OVERUSE" or filtered_rtt > 350:
            rover_state["bitrate"] = int(rover_state["bitrate"] * MULTIPLICATIVE_DECREASE)
            action_log = "⚠️  OVERUSE: Slashing Bitrate"
        elif gcc_state == "UNDERUSE":
            action_log = "⏳ UNDERUSE: Holding Bitrate"
        else:
            rover_state["bitrate"] = min(MAX_BITRATE_KBPS, rover_state["bitrate"] + ADDITIVE_INCREASE)
            action_log = "✅ NORMAL:   Increasing Bitrate"

        rover_state["bitrate"] = max(MIN_BITRATE_KBPS, min(rover_state["bitrate"], MAX_BITRATE_KBPS))

        print(
            f"Raw: {raw_ping:5.1f}ms | Filtered: {filtered_rtt:5.1f}ms | "
            f"Trend: {gradient:+5.1f}ms | GCC: {gcc_state:<8} | "
            f"{action_log} -> {rover_state['bitrate']} kbps"
        )

        ipc_payload = json.dumps({"bitrate": rover_state["bitrate"], "ip": client_ip})
        sock.sendto(ipc_payload.encode(), (UDP_IP, UDP_PORT))

        packet = {
            "type": "telemetry",
            "raw_rtt":      round(raw_ping,      1),
            "filtered_rtt": round(filtered_rtt,  1),
            "bitrate":      rover_state["bitrate"],
        }
        await websocket.send(json.dumps(packet))

        await asyncio.sleep(0.5)


# ─────────────────────────────────────────────────────────────────────────────
# CLIENT HANDLER
# ─────────────────────────────────────────────────────────────────────────────
async def handle_client(websocket):
    print("\n[+] React Operator HUD Connected via WebSockets!")
    telemetry_task = asyncio.create_task(telemetry_loop(websocket))

    try:
        async for message in websocket:
            try:
                data = json.loads(message)
            except json.JSONDecodeError:
                print(f"[!] Malformed JSON received, ignoring: {message!r}")
                continue

            if data.get("type") == "control":
                command = data.get("command", {})
                print(f"[DBG] Raw control packet: {command}")
                apply_motor_command(command)
            else:
                print(f"[?] Unknown message type: {data.get('type')!r}")

    except websockets.exceptions.ConnectionClosed:
        print("[!] Operator HUD disconnected.")
    finally:
        telemetry_task.cancel()
        left_motor.stop()
        right_motor.stop()
        print("[!] Motors stopped — connection closed.")


# ─────────────────────────────────────────────────────────────────────────────
# ENTRY POINT
# ─────────────────────────────────────────────────────────────────────────────
async def main():
    print("Starting MantisWave 5G Rover Backend on Pi 5 (0.0.0.0:8080)...")
    print(f"  Left  motor → DIR={LEFT_DIR_PIN}  PWM={LEFT_PWM_PIN}")
    print(f"  Right motor → DIR={RIGHT_DIR_PIN} PWM={RIGHT_PWM_PIN}")
    
    loop = asyncio.get_running_loop()
    
    # ── Start Black Guard UDP Listener ──
    await loop.create_datagram_endpoint(
        lambda: BlackGuardProtocol(),
        local_addr=('127.0.0.1', 8083)
    )
    print("  [+] Black Guard Safety Listener active on UDP 8083")

    async with websockets.serve(handle_client, "0.0.0.0", 8080):
        await asyncio.Future()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        left_motor.close()
        right_motor.close()
        print("\n[Motors stopped — goodbye]")
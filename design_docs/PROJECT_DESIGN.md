# 5G-Enabled Adaptive Teleoperation Rover

> **Project design** · ECT-104 · Aditya Sharma and Sarvagya Aditya  
> **Platform:** Raspberry Pi 5 rover · 5G tether · Tailscale/WireGuard overlay  
> **Core idea:** keep steering responsive, adapt video to changing network conditions, and let an on-device safety check stop the rover without waiting for an operator.

## At a glance

This project is a remotely operated ground rover built around a Raspberry Pi 5. A React dashboard sends directional commands and receives network telemetry over WebSocket. In parallel, a GStreamer pipeline streams camera video directly to the operator over RTP/JPEG and sends a small copy of each frame to a local visual safety check.

The design addresses three practical problems in mobile teleoperation:

1. **Reachability:** mobile carriers commonly place devices behind carrier-grade NAT, preventing ordinary inbound connections.
2. **Variable network quality:** 5G latency and available bandwidth change over time, affecting both steering and video.
3. **Human reaction delay:** a rover can continue moving during the interval between a hazard appearing on screen and an operator responding.

The system responds with an encrypted Tailscale overlay, delay-aware bitrate adaptation, and a local emergency-stop path. These mechanisms complement one another: the operator remains responsible for navigation, while a narrow onboard detector can interrupt motion when its configured visual threshold is crossed.

## Contents

- [System goals and scope](#system-goals-and-scope)
- [System architecture](#system-architecture)
- [End-to-end data and control flow](#end-to-end-data-and-control-flow)
- [Network and congestion control](#network-and-congestion-control)
- [Video pipeline](#video-pipeline)
- [Black Guard safety subsystem](#black-guard-safety-subsystem)
- [Operator interface](#operator-interface)
- [Interfaces and configuration](#interfaces-and-configuration)
- [Deployment model](#deployment-model)
- [Performance claims and limitations](#performance-claims-and-limitations)
- [Implementation alignment notes](#implementation-alignment-notes)
- [Future directions](#future-directions)

## System goals and scope

### Design goals

- **Keep the control path small:** directional commands and telemetry use one WebSocket connection, separately from the video stream.
- **Preserve a usable view under congestion:** reduce JPEG quality as the target bitrate falls, and reduce resolution at the minimum bitrate.
- **Avoid duplicate camera capture:** split frames inside one GStreamer pipeline rather than opening the webcam separately for streaming and analysis.
- **Make the safety stop independent of the operator link:** send a local UDP stop message directly from the video process to the motor backend.
- **Traverse mobile NAT:** use a Tailscale/WireGuard mesh address so the operator and rover can communicate without carrier port forwarding.

### Scope and assumptions

The documented platform is a four-wheel chassis driven by two Cytron MDD20A motor controllers, a V4L2 USB webcam, a Raspberry Pi 5, and an operator computer. The phone provides mobile network connectivity through USB tethering. Both endpoints run Tailscale.

This is a **teleoperation prototype with a threshold-based safety intervention**, not a fully autonomous navigation stack. It does not map an environment, plan routes, estimate metric depth, or certify that a route is physically safe. The Black Guard detects dark-pixel coverage in the camera image; it is not a general obstacle detector.

## System architecture

```mermaid
flowchart LR
    subgraph EDGE["Operator edge computer"]
        HUD["React HUD<br/>Keyboard + telemetry charts"]
        RX["GStreamer receiver<br/>Native video window"]
    end

    subgraph OVERLAY["5G network + Tailscale / WireGuard overlay"]
        WS["WebSocket :8080<br/>Control + telemetry"]
        RTP["RTP/JPEG over UDP :5000<br/>Live video"]
    end

    subgraph PI["Raspberry Pi 5"]
        BACKEND["rover_backend.py<br/>Async control + RTT + GCC"]
        VIDEO["video_engine.py<br/>GStreamer + Black Guard"]
        CAMERA["USB webcam<br/>V4L2 /dev/video0"]
        TEE["GStreamer tee"]
        MOTOR["GPIO PWM + DIR<br/>Cytron MDD20A ×2"]
    end

    HUD <-->|"WASD / stop JSON · RTT + bitrate JSON"| WS
    WS <--> BACKEND
    CAMERA --> TEE
    TEE -->|"Stream A: encoded frames"| VIDEO
    VIDEO -->|"RTP/JPEG"| RTP
    RTP --> RX
    BACKEND -->|"UDP loopback :8082<br/>bitrate + operator IP"| VIDEO
    VIDEO -->|"UDP loopback :8083<br/>BLACK_STOP"| BACKEND
    BACKEND -->|"GPIO direction + PWM"| MOTOR
```

### Hardware topology

| Component | Responsibility | Interface |
|---|---|---|
| Raspberry Pi 5 | Runs motor/control/telemetry backend and video engine | GPIO, USB, network |
| Cytron MDD20A controllers (×2) | Drive brushed DC motors | Direction and PWM GPIO |
| V4L2 USB webcam | Supplies live camera frames | `/dev/video0` |
| Mobile 5G phone | Provides WAN connectivity to the rover | USB tether |
| Tailscale | Provides an authenticated, encrypted overlay between endpoints | Tailscale interface / `100.x.x.x` address |
| Operator computer | Runs React HUD and a separate video receiver | WebSocket `:8080`, UDP `:5000` |

### Process boundaries

The rover software is split into two Python processes:

- [`rover_backend.py`](src/rover_backend.py) owns the WebSocket server, motor GPIO, RTT sampling, Kalman filter, bitrate controller, and the UDP listener for emergency stops.
- [`video_engine.py`](src/video_engine.py) owns camera capture and the GStreamer pipeline, receives bitrate/IP updates, and evaluates the low-resolution safety-analysis branch.
- [`RoverHUD.jsx`](src/RoverHUD.jsx) runs on the operator computer. It sends keyboard commands and renders telemetry; it does not render the live video itself.

This separation prevents browser rendering work from becoming part of the media path and gives the safety analysis a direct local route to the motor backend.

## End-to-end data and control flow

```mermaid
sequenceDiagram
    autonumber
    participant O as Operator / React HUD
    participant B as Pi backend
    participant V as Pi video engine
    participant C as Webcam + GStreamer
    participant M as Motor drivers

    O->>B: WebSocket control JSON
    B->>M: Set direction and PWM
    B->>B: Ping operator every 500 ms
    B->>B: Kalman-filter RTT, classify delay trend
    B-->>O: WebSocket telemetry JSON
    B->>V: UDP :8082 — bitrate and operator IP
    V->>C: Update/rebuild RTP/JPEG pipeline as needed
    C-->>O: RTP/JPEG video over UDP :5000
    C->>V: 160×120 RGB sample to appsink
    V->>V: Compute dark-pixel coverage
    alt Coverage exceeds 65%
        V->>B: UDP :8083 — BLACK_STOP
        B->>M: Set both PWM outputs to zero
    end
```

### Two distinct feedback loops

1. **Network adaptation loop (about every 500 ms):** the backend measures RTT to the connected operator, smooths it, classifies the delay trend, adjusts the target bitrate, and sends updated telemetry and a local bitrate/IP message.
2. **Visual safety loop (per analyzed video frame):** the video engine inspects a downscaled frame and can send an emergency stop without waiting for a WebSocket message or human reaction.

The control path is therefore not the video path. Congestion may affect both because they share the overlay, but the application protocols and media processing are separate.

## Network and congestion control

### NAT traversal with Tailscale

With USB-tethered mobile service, the rover can sit behind both the phone's NAT and the carrier's CGNAT. The carrier does not generally provide a public address or inbound port forwarding for the rover, so a direct operator-to-rover connection is unreliable or impossible.

Tailscale supplies a WireGuard-backed mesh overlay. Its coordination service helps the devices discover one another and attempt UDP hole punching; application traffic then uses an encrypted peer connection when available. The project uses the endpoints' Tailscale addresses for WebSocket control, RTT measurement, and the video destination, rather than relying on a publicly reachable carrier address.

The project report notes that the USB-tethered path showed additional jitter and elevated latency in development. It reports a 10–25 ms lower baseline RTT on the Tailscale overlay than on the comparable raw USB path. This is a measurement from the reported setup, not a guarantee for other carriers or deployments.

### RTT filtering

The backend sends one ICMP ping to the operator every 500 ms. A missing reply or timeout is represented as a 150 ms sample. To damp individual spikes, it uses a scalar (one-dimensional) Kalman filter:

```text
P⁻ = P + Q
K  = P⁻ / (P⁻ + R)
x  = x + K × (measurement − x)
P  = (1 − K) × P⁻
```

Where:

- `x` is the current estimated RTT.
- `P` is estimated error covariance.
- `Q = 0.1` is process noise.
- `R = 3.0` is measurement noise.
- Initial error estimate is `1.0`; initial RTT estimate is `12 ms`.

The low process noise reflects an assumption that the underlying link quality changes more slowly than individual noisy ping samples. The filtered estimate is used by the congestion controller and is displayed alongside raw RTT in the HUD.

### Delay-based AIMD controller

The controller compares successive filtered RTT estimates. Its delay gradient is:

```text
gradient = current_filtered_rtt − previous_filtered_rtt
```

| State | Condition | Target bitrate action |
|---|---|---|
| **OVERUSE** | Gradient `> +14 ms`, or filtered RTT `> 350 ms` | Multiply current bitrate by `0.8` |
| **UNDERUSE** | Gradient `< −8 ms` | Hold bitrate |
| **NORMAL** | Otherwise | Add `1000 kbps` |

After each decision the target is clamped to **1,000–20,000 kbps**. The deliberately tight `+14 ms` overuse threshold prioritizes protecting the shared control/video link over maximizing video throughput. The profile follows additive-increase/multiplicative-decrease (AIMD): increase gradually in normal conditions, cut more quickly when delay suggests congestion, and do not increase during a sharply improving RTT trend.

The backend sends the target bitrate and operator IP to the video engine as a JSON-encoded UDP datagram on loopback port `8082`. The video engine maps the target to JPEG quality and selects the output resolution.

## Video pipeline

The rover captures the camera once and splits the frames within GStreamer. This avoids competing for exclusive access to `/dev/video0`.

```mermaid
flowchart LR
    CAM["V4L2 webcam<br/>/dev/video0"] --> TEE{"GStreamer tee"}

    TEE --> Q1["Live branch"]
    Q1 --> SCALE["640×480 normally<br/>160×120 at minimum bitrate"]
    SCALE --> JPEG["JPEG encoder<br/>quality follows target bitrate"]
    JPEG --> RTP["RTP/JPEG packetizer<br/>MTU 1200"]
    RTP --> UDP["UDP to operator<br/>port 5000"]
    UDP --> VIEW["Native GStreamer<br/>video window"]

    TEE --> Q2["Leaky queue<br/>drop if analysis lags"]
    Q2 --> SMALL["Scale + convert<br/>160×120 RGB"]
    SMALL --> SINK["appsink<br/>max-buffers=1, drop"]
    SINK --> SAFE["NumPy safety analysis"]
```

### Adaptive encoding and resolution

The report specifies two output sizes:

- **Normal:** `640×480` at `30 fps`.
- **At or below `1,000 kbps`:** `160×120` to reduce the video load during severe congestion.

The video engine normalizes target bitrate against the `20,000 kbps` ceiling, squares that normalized value, and scales it to an integer JPEG quality between 1 and 100. This nonlinear mapping reduces quality more strongly at lower target rates. The report describes the pipeline restarting when the bitrate changes significantly (at least `500 kbps`) or the destination IP changes, with a three-second restart debounce.

The safety-analysis branch uses a **leaky queue** and a one-buffer appsink. If analysis cannot keep up, stale frames are discarded rather than allowed to back-pressure the live video branch.

### Operator-side rendering

Video is intentionally not transported through React or the browser's media/rendering stack. The operator runs a native GStreamer receiver that depayloads RTP/JPEG, decodes JPEG, converts the format, and renders with `autovideosink`. The receiver uses `sync=false` to avoid waiting for presentation timestamps.

The project report estimates **15–40 ms** video display latency under nominal 5G conditions for its setup. That figure is network- and hardware-dependent; it is not a hard real-time bound.

## Black Guard safety subsystem

### Detection and stop path

For each sampled frame, the appsink callback maps the GStreamer buffer and views it as a `160×120×3` NumPy array without an additional frame copy. For each pixel it marks the pixel as dark when every RGB channel is below `85`:

```python
blackish = (r < 85) & (g < 85) & (b < 85)
dark_coverage = blackish.sum() / (160 * 120)
```

If dark coverage is **greater than 65%**, the video process sends the ASCII datagram `BLACK_STOP` to `127.0.0.1:8083`. The backend's `BlackGuardProtocol` receives it and immediately sets both motor PWM outputs to zero. A five-second cooldown in the video process prevents the detector from repeatedly issuing the same stop while the scene remains dark.

```mermaid
flowchart TD
    FRAME["GStreamer appsink frame<br/>160×120 RGB"] --> MASK["Vectorized NumPy mask<br/>R < 85 AND G < 85 AND B < 85"]
    MASK --> RATIO["Compute dark-pixel fraction"]
    RATIO --> CHECK{"Fraction > 0.65?"}
    CHECK -->|"No"| NEXT["Continue with next frame"]
    CHECK -->|"Yes"| COOLDOWN["Check 5-second cooldown"]
    COOLDOWN --> SEND["Send BLACK_STOP<br/>UDP loopback :8083"]
    SEND --> BACKEND["Backend safety listener"]
    BACKEND --> STOP["Set left + right PWM to zero"]
```

### Why the pipeline uses a tee

An earlier OpenCV-based approach attempted separate camera access and frame processing. The report documents three issues: V4L2 device contention with GStreamer's capture element, blocking analysis work, and resulting pipeline stalls. The tee-based design shares buffers after a single capture, while the small analysis branch is allowed to drop frames under load.

The report estimates NumPy analysis itself at **under 2 ms** on the Pi 5, versus **80–150 ms** for the discarded OpenCV approach. These are reported measurements for this implementation and hardware; actual frame-to-stop time also includes pipeline scheduling and the GPIO update.

### Safety boundary

Black Guard is a fast, local *intervention*, not a complete safety system. A color threshold can mistake dark scene content for a hazard and can miss hazards that are not dark or do not occupy enough of the frame. It has no depth estimate, obstacle geometry, braking-distance model, or independent hardware safety channel. Physical testing, a reliable stop mechanism, and additional sensing would be required before relying on the rover in hazardous environments.

## Operator interface

The React HUD in [`RoverHUD.jsx`](src/RoverHUD.jsx) uses a WebSocket connection to the Pi backend and provides:

- **Keyboard driving:** W/A/S/D directional commands and Space for a stop command.
- **Network health:** live raw and filtered RTT values.
- **Congestion visibility:** a time series for RTT and a step chart for target bitrate.
- **Video reception instructions:** a GStreamer command for a separate native video window.

Telemetry messages carry the raw RTT, filtered RTT, and target bitrate. The dashboard retains the most recent **40 samples** for its charts. Keeping the video window separate means the dashboard can focus on control and telemetry without adding browser video decode and compositing to the live view.

The backend maps direction commands into two motor channels. Forward and reverse drive both motors in the same direction; left and right pivot by driving the wheels in opposite directions. The configured default PWM speed is `0.70` (70%), at a PWM frequency of `1,000 Hz`. Speed values supplied to the backend are clamped to `[0.0, 1.0]`.

## Interfaces and configuration

### Network and local IPC

| Path | Direction | Payload / purpose |
|---|---|---|
| WebSocket `:8080` over Tailscale | HUD ↔ backend | JSON control commands and telemetry |
| UDP `:5000` over Tailscale | Video engine → operator | RTP/JPEG camera stream |
| UDP loopback `:8082` | Backend → video engine | JSON target bitrate and operator IP |
| UDP loopback `:8083` | Video engine → backend | `BLACK_STOP` emergency-stop datagram |

The control and telemetry messages share the WebSocket connection. Video is a separate RTP/JPEG stream. The two Pi-local UDP ports keep process-to-process coordination off the mobile network.

### Motor GPIO mapping

| Channel | Direction pin | PWM pin |
|---|---:|---:|
| Left | GPIO 20 | GPIO 26 |
| Right | GPIO 16 | GPIO 19 |

The backend uses `gpiozero` with the `LGPIOFactory` pin implementation for Raspberry Pi 5 GPIO access.

### Tunable values in the implementation

| Parameter | Value |
|---|---:|
| Telemetry / RTT interval | 500 ms |
| Default motor speed | 70% |
| PWM frequency | 1,000 Hz |
| Kalman process noise `Q` | 0.1 |
| Kalman measurement noise `R` | 3.0 |
| GCC overuse threshold | +14 ms |
| GCC underuse threshold | −8 ms |
| Severe-RTT bitrate decrease condition | Filtered RTT > 350 ms |
| AIMD additive increase | 1,000 kbps per normal cycle |
| AIMD multiplicative decrease | 0.8× current bitrate |
| Target bitrate range | 1,000–20,000 kbps |
| Black Guard dark channel threshold | RGB channels each < 85 |
| Black Guard coverage threshold | >65% |
| Black Guard retrigger cooldown | 5 s |

## Deployment model

The report's topology requires the following components to be running on the appropriate machines:

1. **On the Pi:** connect the webcam, motor drivers, and mobile tether; bring up Tailscale; run the motor/control backend and video engine.
2. **On the operator computer:** join the same Tailscale network; run the React HUD and a GStreamer UDP receiver listening on port `5000`.
3. **Verify reachability and direction:** the HUD connects to the Pi's Tailscale address on WebSocket port `8080`; the backend learns the operator address from that connection and supplies it to the video engine.

The checked-in HUD currently contains a literal example Tailscale IP. It must be set to the actual Pi address before use. The project report describes the architecture and receiver pipeline but does not define a packaging, service-management, credential-provisioning, or production deployment process.

## Performance claims and limitations

The report gives the following project-specific results and targets:

| Measure | Reported figure | Interpretation |
|---|---:|---|
| Nominal RTT | Sub-50 ms; conclusion also cites sub-30 ms control RTT | Setup-specific, varies with carrier, signal, and route |
| Native video display | 15–40 ms under nominal conditions | Network transit plus decode; not an end-to-end guarantee |
| NumPy safety analysis | Under 2 ms | Analysis operation estimate, not the entire stop path |
| Analysis improvement over discarded OpenCV approach | 40×–75× | Based on reported 80–150 ms OpenCV overhead |
| Adaptive target bitrate span | 1,000–20,000 kbps | A 20:1 configured range; not a claim that every link sustains it |

These figures are included as **measurements or estimates reported in the ECT-104 technical report**, not independently reproduced benchmarks. Real performance depends on camera, CPU load, carrier scheduling, signal quality, Tailscale routing, and the operator receiver.

The adaptive controller observes RTT as a proxy for congestion; it does not directly measure available bandwidth or packet loss on the video stream. A low-latency path can still have limited throughput, and ICMP behavior may differ from the media path. This makes the controller a practical delay-based heuristic rather than a universal network-capacity estimator.

## Implementation alignment notes

The design above explains the intended behavior in the report. A few checked-in frontend/backend details should be aligned before presenting every control as operational:

- The HUD sends `BACK` for the S key, while the backend recognizes `backward`. As currently written, the backend's fallback behavior stops the motors instead of reversing.
- The HUD's chaos button sends a `chaos_toggle` message, but the backend only dispatches `control` messages. The button therefore has no matching backend behavior.
- The HUD uses a hard-coded example Pi address (`100.100.217.20`); this needs to match the actual Tailscale address at deployment.
- The report describes Space as an emergency stop. The HUD sends `EMERGENCY STOP`, which currently reaches the backend's fallback stop behavior rather than a dedicated named stop command. The physical result is a stop, but an explicit shared command contract would be clearer and safer.

These are implementation integration gaps, not changes to the intended architecture. Resolving them would make the operator controls and the written command table agree exactly.

## Future directions

The report identifies four extensions that build on the current architecture:

1. **Hardware-accelerated H.265:** replace JPEG with an efficient video codec to reduce bandwidth at comparable visual quality.
2. **Stereo depth sensing:** replace or augment dark-pixel coverage with geometric depth and obstacle/drop-off estimation.
3. **Predictive congestion control:** forecast short-term RTT changes and reduce video load before a threshold crossing.
4. **Multi-rover operation:** extend the mesh and telemetry architecture to support multiple independently controlled vehicles.

## Technical source

This design document is based on the project report [`ECT104_Report.pdf`](ECT104_Report.pdf) and the implementation in [`src/rover_backend.py`](src/rover_backend.py), [`src/video_engine.py`](src/video_engine.py), and [`src/RoverHUD.jsx`](src/RoverHUD.jsx). Where a report-level description differs from the checked-in code, the implementation alignment section calls out the discrepancy.

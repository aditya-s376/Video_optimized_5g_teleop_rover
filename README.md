# 5G-Enabled Adaptive Teleoperation Rover

A Raspberry Pi 5 rover that combines remote motor control, adaptive video streaming, and an onboard visual emergency-stop path. The operator uses a React dashboard over a Tailscale-secured connection, while a separate GStreamer pipeline streams camera video and analyzes frames locally.

> **Project status:** prototype. Black Guard is a threshold-based visual intervention, not a certified or general-purpose obstacle-avoidance system.

## Project design

Read the [detailed design document](design_docs/PROJECT_DESIGN.md) for the architecture diagrams, data flows, Kalman filter and AIMD controller, GStreamer pipeline, Black Guard safety path, network interfaces, and implementation notes.

## Main components

| Component | Role |
|---|---|
| [`src/rover_backend.py`](src/rover_backend.py) | WebSocket control and telemetry, GPIO motor control, RTT filtering, bitrate adaptation, and emergency-stop listener |
| [`src/video_engine.py`](src/video_engine.py) | GStreamer camera pipeline, RTP/JPEG transmission, and Black Guard frame analysis |
| [`src/RoverHUD.jsx`](src/RoverHUD.jsx) | React operator controls and live network/bitrate charts |
| [`design_docs/ECT104_Report.pdf`](design_docs/ECT104_Report.pdf) | Technical project report |

## Key design ideas

- **NAT traversal:** Tailscale/WireGuard connects the rover and operator across mobile carrier NAT.
- **Delay-aware video adaptation:** a 1D Kalman filter smooths RTT measurements before a delay-based AIMD controller adjusts the video target bitrate.
- **Decoupled media path:** RTP/JPEG video is rendered by a native GStreamer receiver rather than through the browser UI.
- **Local safety stop:** a GStreamer tee feeds a low-resolution NumPy detector, which can signal the motor backend over loopback UDP.

## Demonstrations

- [GCC bitrate adaptation](demo_videos/GCCmodule_test_at_increasing_range.mp4)
- [Black Guard safety test](demo_videos/Safety_test_black_guard.mp4)
- [Safety test under high latency](demo_videos/Safety_test_with_very_high_latency.mp4)

import os
import time
import socket
import threading
import json
import numpy as np

import gi
gi.require_version('Gst', '1.0')
from gi.repository import Gst

Gst.init(None)

current_pipeline = None
current_bitrate = 5000
LAPTOP_IP = None  
UDP_VIDEO_PORT = "5000"
last_restart_time = 0

# ── BLACK GUARD CONSTANTS ──
last_black_stop_time = 0.0
BLACK_COOLDOWN_SEC = 5.0

def send_emergency_stop():
    """Fire a rapid UDP IPC to the motor backend to cut power."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.sendto(b"BLACK_STOP", ("127.0.0.1", 8083))
    s.close()

def on_new_sample(sink):
    """Callback for the appsink tee to analyze the RGB frame."""
    global last_black_stop_time
    
    sample = sink.emit("pull-sample")
    if not sample: 
        return Gst.FlowReturn.ERROR

    # Skip analysis if we are in the 5-second cooldown
    if time.time() - last_black_stop_time < BLACK_COOLDOWN_SEC:
        return Gst.FlowReturn.OK

    buf = sample.get_buffer()
    result, mapinfo = buf.map(Gst.MapFlags.READ)
    
    if result:
        try:
            # Reconstruct the 160x120 RGB frame directly into a Numpy array
            arr = np.ndarray(shape=(120, 160, 3), dtype=np.uint8, buffer=mapinfo.data)
            
            # Extract color channels
            r = arr[:, :, 0].astype(int)
            g = arr[:, :, 1].astype(int)
            b = arr[:, :, 2].astype(int)
            
            # Numpy Vectorized condition: Relaxed to catch "greyish black" (value < 85)
            blackish_mask = (r < 85) & (g < 85) & (b < 85)
            blackish_ratio = np.sum(blackish_mask) / (160 * 120)
            
            # Trigger if a large blackish object covers > 65% of the screen
            if blackish_ratio > 0.65:  
                last_black_stop_time = time.time()
                print(f"\n[⚫ BLACK GUARD] Large Greyish-Black Object Detected ({blackish_ratio*100:.1f}%)! Issuing EMERGENCY STOP.")
                send_emergency_stop()
                
        finally:
            buf.unmap(mapinfo)
            
    return Gst.FlowReturn.OK

def start_gstreamer(target_bitrate_kbps, target_ip):
    global current_pipeline
    
    if not target_ip:
        print("[!] Cannot start video: No target IP available yet.")
        return

    # Cleanly reap the previous pipeline
    if current_pipeline:
        print("[*] Terminating previous GStreamer pipeline...")
        current_pipeline.set_state(Gst.State.NULL)
        current_pipeline = None

    time.sleep(0.5) 

    print(f"\n[*] GStreamer UDP adjusting to {target_bitrate_kbps} kbps targeting {target_ip}")

    # Normalize bitrate to a 0.0 - 1.0 scale (capped at 20000)
    normalized_br = max(0.0, min(1.0, target_bitrate_kbps / 20000.0))
    quality = int(max(1, (normalized_br**2) * 100))
    
    print(f"[*] Forcing JPEG Quality to: {quality}/100")
    if target_bitrate_kbps <= 1000:
        width, height = 160, 120
        print("[!] SEVERE CONGESTION: Dropping resolution to 160x120")
    else:
        width, height = 640, 480
        
    # Build the tee pipeline:
    # Branch 1 (Live Feed) -> Scales to target resolution, encodes to JPEG, sends over UDP.
    # Branch 2 (Black Guard) -> Forces a 160x120 RGB scale, funnels into appsink for Python Numpy logic.
    pipeline_cmd = (
        f"v4l2src device=/dev/video0 ! video/x-raw,width={width},height={height},framerate=30/1 ! tee name=t "
        f"t. ! queue ! videoconvert ! jpegenc quality={quality} ! rtpjpegpay mtu=1200 ! "
        f"udpsink host={target_ip} port={UDP_VIDEO_PORT} sync=false async=false "
        f"t. ! queue leaky=1 ! videoscale ! videoconvert ! video/x-raw,width=160,height=120,format=RGB ! "
        f"appsink name=black_sink emit-signals=True max-buffers=1 drop=True"
    )

    try:
        current_pipeline = Gst.parse_launch(pipeline_cmd)
        
        # Connect Black Guard appsink
        appsink = current_pipeline.get_by_name("black_sink")
        appsink.connect("new-sample", on_new_sample)
        
        current_pipeline.set_state(Gst.State.PLAYING)
    except Exception as e:
        print(f"[!] Pipeline launch failed: {e}")

def udp_listener():
    global current_bitrate, LAPTOP_IP, last_restart_time
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 8082))
    print("[*] Video Engine listening for IPC payloads on UDP 8082...")

    while True:
        data, addr = sock.recvfrom(1024)
        try:
            payload = json.loads(data.decode())
            new_bitrate = int(payload["bitrate"])
            new_ip = payload["ip"]
            
            # Only trigger a restart if bitrate changed significantly OR the Operator IP changed
            if abs(new_bitrate - current_bitrate) >= 500 or new_ip != LAPTOP_IP:
                current_bitrate = new_bitrate
                LAPTOP_IP = new_ip
                
                # Debounce: Prevent the Stutter of Death during rapid GCC adjustments
                if time.time() - last_restart_time > 3.0:
                    start_gstreamer(current_bitrate, LAPTOP_IP)
                    last_restart_time = time.time()
                    
        except Exception as e:
            print(f"[!] IPC Parse Error: {e}")

if __name__ == "__main__":
    try:
        udp_thread = threading.Thread(target=udp_listener, daemon=True)
        udp_thread.start()
        
        print("[*] Waiting for initial Tailscale IP from React Operator HUD...")
        
        # Keep the main thread alive since GStreamer is running asynchronously via gi
        from gi.repository import GLib
        loop = GLib.MainLoop()
        loop.run()
            
    except KeyboardInterrupt:
        print("\n[!] Shutting down UDP stream...")
        if current_pipeline:
            current_pipeline.set_state(Gst.State.NULL)
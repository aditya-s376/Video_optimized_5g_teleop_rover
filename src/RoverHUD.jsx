import React, { useState, useEffect, useRef } from 'react';
import { LineChart, Line, XAxis, YAxis, CartesianGrid, Tooltip, ResponsiveContainer } from 'recharts';

const PI_IP_ADDRESS = "100.100.217.20"; // <--- REPLACE WITH ACTUAL PI 5 IP

const RoverHUD = () => {
  const [metrics, setMetrics] = useState({ rtt: 12, bitrate: 5000 });
  const [history, setHistory] = useState([]); 
  const wsRef = useRef(null);

  useEffect(() => {
    wsRef.current = new WebSocket(`ws://${PI_IP_ADDRESS}:8080`);

    wsRef.current.onmessage = (event) => {
      const data = JSON.parse(event.data);
      if (data.type === 'telemetry') {
        setMetrics({ rtt: data.filtered_rtt, bitrate: data.bitrate });

        setHistory(prev => {
          const newPoint = {
            time: new Date().toLocaleTimeString().split(' ')[0],
            raw: data.raw_rtt,
            filtered: data.filtered_rtt,
            bitrate: data.bitrate
          };
          const updated = [...prev, newPoint];
          return updated.slice(-40); 
        });
      }
    };
    return () => {
      if (wsRef.current) wsRef.current.close();
    };
  }, []);

  useEffect(() => {
    const handleKeyDown = (e) => {
      const key = e.key.toUpperCase();
      if (['W', 'A', 'S', 'D', ' '].includes(key)) {
        if (key === ' ') e.preventDefault(); 
        const commandMap = { 'W': 'FORWARD', 'S': 'BACK', 'A': 'LEFT', 'D': 'RIGHT', ' ': 'EMERGENCY STOP' };

        if (wsRef.current && wsRef.current.readyState === WebSocket.OPEN) {
          wsRef.current.send(JSON.stringify({
            type: 'control',
            command: { motor: commandMap[key] }
          }));
        }
      }
    };

    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, []);

  const triggerChaos = () => {
    if (wsRef.current && wsRef.current.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify({ type: 'chaos_toggle' }));
    }
  };

  return (
    <div style={{ backgroundColor: '#111', color: '#0f0', padding: '20px', minHeight: '100vh', fontFamily: 'monospace' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '20px' }}>
        <h1 style={{ margin: 0 }}>🛰️ MantisWave Telemetry Dashboard</h1>
        <button onClick={triggerChaos} style={{ padding: '10px 20px', cursor: 'pointer', background: '#222', color: '#0f0', border: '1px solid #0f0', fontWeight: 'bold' }}>
          TOGGLE NETWORK CHAOS (C)
        </button>
      </div>

      <div style={{ display: 'flex', gap: '20px', marginBottom: '20px' }}>
        <div style={{ border: '1px solid #333', padding: '15px', flex: 1, backgroundColor: '#000' }}>
          <small style={{ color: '#888' }}>FILTERED CONTROL LATENCY</small>
          <h2 style={{ margin: '5px 0 0 0', color: metrics.rtt > 35 ? '#ff4444' : '#0f0' }}>{metrics.rtt} ms</h2>
        </div>
        <div style={{ border: '1px solid #333', padding: '15px', flex: 1, backgroundColor: '#000' }}>
          <small style={{ color: '#888' }}>TARGET VIDEO BITRATE</small>
          <h2 style={{ margin: '5px 0 0 0', color: '#00ccff' }}>{metrics.bitrate} kbps</h2>
        </div>
      </div>

      <div style={{ backgroundColor: '#000', padding: '15px', border: '1px solid #333', marginBottom: '20px', textAlign: 'center' }}>
        <h3 style={{ margin: '0 0 10px 0', fontSize: '14px', color: '#aaa', textAlign: 'left' }}>UDP VIDEO INSTRUCTION</h3>
        <p style={{color: '#aaa'}}>Video is decoupled from React for zero-latency UDP streaming.<br/>Run the following command in a separate terminal on this laptop to view the feed:</p>
        <code style={{backgroundColor: '#222', padding: '10px', display: 'block', marginTop: '10px', color: '#fff'}}>
          gst-launch-1.0 -v udpsrc port=5000 ! application/x-rtp,media=video,clock-rate=90000,encoding-name=JPEG,payload=26 ! rtpjpegdepay ! jpegdec ! videoconvert ! autovideosink sync=false
        </code>
      </div>

      <div style={{ height: '250px', backgroundColor: '#000', padding: '15px', border: '1px solid #333', marginBottom: '20px' }}>
        <h3 style={{ margin: '0 0 10px 0', fontSize: '14px', color: '#aaa' }}>1D KALMAN FILTER</h3>
        <ResponsiveContainer width="100%" height="90%">
          <LineChart data={history}>
            <CartesianGrid strokeDasharray="3 3" stroke="#222" vertical={false} />
            <XAxis dataKey="time" hide />
            <YAxis domain={[0, 120]} stroke="#555" tick={{ fill: '#555' }} />
            <Tooltip contentStyle={{ backgroundColor: '#000', border: '1px solid #333', color: '#fff' }} itemStyle={{ color: '#fff' }} />
            <Line type="monotone" dataKey="raw" stroke="#444" strokeWidth={1} dot={false} isAnimationActive={false} name="Raw 5G Ping" />
            <Line type="monotone" dataKey="filtered" stroke="#0f0" strokeWidth={3} dot={false} isAnimationActive={false} name="Filtered RTT" />
          </LineChart>
        </ResponsiveContainer>
      </div>

      <div style={{ height: '250px', backgroundColor: '#000', padding: '15px', border: '1px solid #333' }}>
        <h3 style={{ margin: '0 0 10px 0', fontSize: '14px', color: '#aaa' }}>AIMD CONGESTION CONTROL</h3>
        <ResponsiveContainer width="100%" height="90%">
          <LineChart data={history}>
            <CartesianGrid strokeDasharray="3 3" stroke="#222" vertical={false} />
            <XAxis dataKey="time" hide />
            <YAxis domain={[0, 6000]} stroke="#555" tick={{ fill: '#555' }} />
            <Tooltip contentStyle={{ backgroundColor: '#000', border: '1px solid #333', color: '#fff' }} itemStyle={{ color: '#fff' }} />
            <Line type="stepAfter" dataKey="bitrate" stroke="#00ccff" strokeWidth={3} dot={false} isAnimationActive={false} name="Video Bitrate (kbps)" />
          </LineChart>
        </ResponsiveContainer>
      </div>
    </div>
  );
};

export default RoverHUD;


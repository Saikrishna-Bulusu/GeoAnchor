'use client';
import { useCallback, useEffect, useRef, useState } from 'react';
import { getJSON } from '@/lib/api';
import { COL, sizeCanvas } from '@/lib/viz';

/**
 * The board over time: temperature, power, CPU load and memory, sampled by the
 * API every 2 s whether or not a layer is running (/api/board/history).
 *
 * Only temperature carries bands, because only temperature has a limit that
 * changes what the board does: the Pi 5 starts to throttle at 80 C and hard
 * limits at 85 C. Power, load and memory are context for a latency spike, not
 * pass/fail, so they are drawn in the neutral steel line.
 */
const SERIES = [
  { k: 'temp_c', label: 'CPU temperature', unit: '°C', bands: [70, 80], lo: 30,
    why: 'amber from 70 °C; red from 80 °C, where the Pi 5 starts to throttle' },
  { k: 'power_w', label: 'board power', unit: 'W', lo: 0,
    why: 'from the PMIC rails via vcgencmd; no limit drawn' },
  { k: 'cpu_pct', label: 'CPU load', unit: '%', lo: 0, hiFix: 100,
    why: 'all four cores, from psutil' },
  { k: 'ram_used_gb', label: 'memory in use', unit: 'GB', lo: 0, hiKey: 'ram_total_gb',
    why: 'used of the total, from psutil' },
];

function draw(cv, rows, s, hover) {
  const { g, W, H, dpr } = sizeCanvas(cv);
  g.clearRect(0, 0, W, H);
  const PL = 46 * dpr, PR = 10 * dpr, PT = 10 * dpr, PB = 22 * dpr;
  const w = W - PL - PR, h = H - PT - PB;
  const pts = rows.filter((r) => Number.isFinite(r[s.k]));
  if (pts.length < 2 || w <= 0 || h <= 0) return;
  const t1 = pts[pts.length - 1].t_unix, t0 = pts[0].t_unix;
  const vals = pts.map((r) => r[s.k]);
  const top = s.hiFix ?? (s.hiKey && Number.isFinite(pts[0][s.hiKey]) ? pts[0][s.hiKey]
    : Math.max(...vals) * 1.15);
  const hi = s.bands ? Math.max(top, s.bands[1] + 5) : top;
  const lo = Math.min(s.lo, ...vals);
  const X = (t) => PL + ((t - t0) / Math.max(1, t1 - t0)) * w;
  const Y = (v) => PT + h - ((v - lo) / Math.max(1e-6, hi - lo)) * h;

  if (s.bands) {
    const zone = (a, b, col) => { g.fillStyle = col; g.fillRect(PL, Y(b), w, Y(a) - Y(b)); };
    zone(lo, s.bands[0], 'rgba(63,185,80,0.055)');
    zone(s.bands[0], s.bands[1], 'rgba(210,153,34,0.09)');
    zone(s.bands[1], hi, 'rgba(248,81,73,0.10)');
    g.save(); g.setLineDash([5 * dpr, 4 * dpr]);
    g.font = `${9.5 * dpr}px ui-monospace, Menlo, monospace`;
    s.bands.forEach((e, i) => {
      g.strokeStyle = i ? COL.bad : COL.warn; g.fillStyle = g.strokeStyle;
      g.beginPath(); g.moveTo(PL, Y(e)); g.lineTo(PL + w, Y(e)); g.stroke();
      g.fillText(String(e), PL + 4 * dpr, Y(e) - 4 * dpr);
    });
    g.restore();
  }
  g.strokeStyle = COL.line; g.lineWidth = 1 * dpr;
  g.strokeRect(PL, PT, w, h);

  g.lineWidth = 2 * dpr; g.lineCap = 'round'; g.lineJoin = 'round';
  for (let i = 1; i < pts.length; i++) {
    const v = pts[i][s.k];
    g.strokeStyle = s.bands ? (v >= s.bands[1] ? COL.bad : v >= s.bands[0] ? COL.warn : COL.good) : COL.steel;
    g.beginPath(); g.moveTo(X(pts[i - 1].t_unix), Y(pts[i - 1][s.k])); g.lineTo(X(pts[i].t_unix), Y(v)); g.stroke();
  }

  g.fillStyle = COL.faint;
  g.font = `${10 * dpr}px ui-monospace, Menlo, monospace`;
  g.textAlign = 'right';
  [hi, (hi + lo) / 2, lo].forEach((v) => g.fillText(v >= 100 ? v.toFixed(0) : v.toFixed(1), PL - 6 * dpr, Y(v) + 3.5 * dpr));
  g.textAlign = 'left';
  const span = t1 - t0;
  const stepS = span > 1800 ? 600 : span > 600 ? 300 : span > 180 ? 60 : 30;
  for (let t = t1; t >= t0; t -= stepS) {
    const m = (t1 - t) / 60;
    g.fillText(m === 0 ? 'now' : `-${m >= 1 ? m.toFixed(0) + 'm' : (m * 60).toFixed(0) + 's'}`, X(t) - 10 * dpr, H - 7 * dpr);
  }

  if (hover != null) {
    const x = PL + hover * w;
    const t = t0 + hover * (t1 - t0);
    const near = pts.reduce((a, b) => (Math.abs(b.t_unix - t) < Math.abs(a.t_unix - t) ? b : a));
    g.strokeStyle = 'rgba(255,255,255,0.5)'; g.lineWidth = 1 * dpr;
    g.beginPath(); g.moveTo(x, PT); g.lineTo(x, PT + h); g.stroke();
    g.beginPath(); g.arc(X(near.t_unix), Y(near[s.k]), 4.5 * dpr, 0, Math.PI * 2);
    g.fillStyle = COL.ink; g.fill();
  }
}

function HealthChart({ rows, s, hover, onHover }) {
  const canvas = useRef(null);
  const redraw = useCallback(() => { if (canvas.current) draw(canvas.current, rows, s, hover); }, [rows, s, hover]);
  useEffect(() => { redraw(); }, [redraw]);
  useEffect(() => {
    if (!canvas.current || typeof ResizeObserver === 'undefined') return undefined;
    const ro = new ResizeObserver(() => redraw());
    ro.observe(canvas.current);
    return () => ro.disconnect();
  }, [redraw]);
  return (
    <div style={{ position: 'relative', height: '100%' }}>
      <canvas ref={canvas} style={{ position: 'absolute', inset: 0, width: '100%', height: '100%', cursor: 'crosshair' }}
              onPointerMove={(e) => {
                const b = e.currentTarget.getBoundingClientRect();
                onHover(Math.max(0, Math.min(1, (e.clientX - b.left - 46) / Math.max(1, b.width - 56))));
              }}
              onPointerLeave={() => onHover(null)} />
    </div>
  );
}

const fmtV = (s, r) => {
  if (!r || !Number.isFinite(r[s.k])) return '--';
  const v = r[s.k];
  if (s.k === 'ram_used_gb' && Number.isFinite(r.ram_total_gb)) return `${v.toFixed(1)} / ${r.ram_total_gb.toFixed(0)} GB`;
  return `${v.toFixed(s.k === 'power_w' ? 2 : 0)} ${s.unit}`;
};

export function useHealth(live) {
  const [rows, setRows] = useState([]);
  const [hover, setHover] = useState(null);
  const [err, setErr] = useState(null);

  useEffect(() => {
    if (!live) return undefined;
    let stop = false;
    const pull = () => getJSON('/api/board/history')
      .then((d) => { if (!stop) { setRows(d.rows || []); setErr(null); } })
      .catch((e) => !stop && setErr(String(e.message || e)));
    pull();
    const h = setInterval(pull, 5000);
    return () => { stop = true; clearInterval(h); };
  }, [live]);

  const last = rows[rows.length - 1];
  const at = hover == null || rows.length < 2 ? last
    : rows[Math.round(hover * (rows.length - 1))];
  const throttled = last?.throttled && last.throttled !== '0x0';

  return {
    meta: err ? 'history unavailable' : rows.length
      ? `last ${Math.max(1, Math.round((last.t_unix - rows[0].t_unix) / 60))} min · every 2 s`
      : 'collecting',
    right: throttled ? <span className="badge bad">throttled {last.throttled}</span>
      : last ? <span className="badge">not throttled</span> : null,
    body: (
      <div className="grid-1px">
        {SERIES.map((s) => (
          <div className="chart" key={s.k}>
            <div className="head">
              <span className="title" style={{ cursor: 'default' }} title={s.why}>{s.label}</span>
              <span className="spacer" />
              <span className="read">{fmtV(s, at)}</span>
            </div>
            <div className="plot">
              {rows.length >= 2
                ? <HealthChart rows={rows} s={s} hover={hover} onHover={setHover} />
                : <p className="note" style={{ padding: '24px 12px' }}>
                    {err ? `Cannot read /api/board/history: ${err}` : 'Collecting the first samples.'}
                  </p>}
            </div>
          </div>
        ))}
      </div>
    ),
  };
}

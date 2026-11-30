'use client';
import { useCallback, useEffect, useRef } from 'react';
import { COL, sizeCanvas } from '@/lib/viz';

/**
 * Where each fix's time went, stage by stage, as one stacked bar per fix.
 *
 * The processing layer already writes `stage_ms` into every record; this is
 * the only place it is drawn. The stages are pipeline ORDER, so they take one
 * ordered steel ramp, light to dark -- green, amber and red stay reserved for
 * pass/fail, as they are everywhere else on this page. `other` is what the
 * stages do not account for (bus hops, queueing, covariance), taken from the
 * record's own latency, so a bar's height is always the latency the Latency
 * graph shows.
 *
 * Rows are filtered exactly as `toRows` filters them (a record needs an actual
 * position), so a hover index here is the same fix as in the graphs above.
 */
export const STAGES = [
  ['rectify', 'rectify', '#d3e2f0'],
  ['detect_frame', 'detect frame', '#a9c4de'],
  ['load_reference', 'load reference', '#7fa6cc'],
  ['match', 'match', '#5980a6'],
  ['ransac', 'RANSAC', '#3d5a78'],
  ['decode', 'decode', '#2b3f55'],
];
const OTHER = ['other', 'other (bus, queue)', '#4a5563'];

export function stageRows(records) {
  return (records || [])
    .filter((r) => r.actual_gps && r.actual_gps.lat != null)
    .map((r) => {
      const s = r.stage_ms || {};
      const parts = STAGES.map(([k]) => (Number.isFinite(s[k]) ? s[k] : 0));
      const sum = parts.reduce((a, b) => a + b, 0);
      const total = Number.isFinite(r.latency_ms) ? r.latency_ms : sum;
      return { parts: [...parts, Math.max(0, total - sum)], total, t: r.t_unix, ok: !!r.accepted };
    });
}

export function StageLegend() {
  return (
    <span className="stage-legend">
      {[...STAGES, OTHER].map(([k, label, c]) => (
        <span key={k}><i style={{ background: c }} />{label}</span>
      ))}
    </span>
  );
}

function draw(cv, rows, o) {
  const { g, W, H, dpr } = sizeCanvas(cv);
  g.clearRect(0, 0, W, H);
  const PL = 46 * dpr, PR = 10 * dpr, PT = 10 * dpr, PB = 22 * dpr;
  const w = W - PL - PR, h = H - PT - PB;
  const d0 = o.domain ? Math.max(0, o.domain[0]) : 0;
  const d1 = o.domain ? Math.min(rows.length - 1, o.domain[1]) : rows.length - 1;
  const win = rows.slice(d0, d1 + 1);
  if (!win.length || w <= 0 || h <= 0) return;

  const hi = Math.max(o.budget * 1.15, ...win.map((r) => r.total)) * 1.05;
  const n = d1 - d0 + 1;
  const slot = w / n;
  const bw = Math.max(1 * dpr, slot - (slot > 4 * dpr ? 2 * dpr : 0));   // 2 px surface gap when there is room
  const X = (i) => PL + (i - d0) * slot + (slot - bw) / 2;
  const Y = (v) => PT + h - (v / hi) * h;

  g.strokeStyle = COL.line; g.lineWidth = 1 * dpr;
  g.strokeRect(PL, PT, w, h);

  const colours = [...STAGES.map((s) => s[2]), OTHER[2]];
  for (let i = d0; i <= d1; i++) {
    let acc = 0;
    rows[i].parts.forEach((v, j) => {
      if (v <= 0) return;
      g.fillStyle = colours[j];
      g.fillRect(X(i), Y(acc + v), bw, Y(acc) - Y(acc + v));
      acc += v;
    });
    if (!rows[i].ok) {            // rejected fixes are marked as on the other graphs
      if (bw >= 4 * dpr) {
        g.strokeStyle = COL.bad; g.lineWidth = 1.2 * dpr;
        g.strokeRect(X(i), Y(rows[i].total), bw, Y(0) - Y(rows[i].total));
      } else {
        // Hundreds of hairline bars: an outline per bar would paint the whole
        // chart red and hide the stages, so mark the rejection under the axis.
        g.fillStyle = COL.bad;
        g.fillRect(X(i), Y(0) + 2 * dpr, Math.max(bw, 1 * dpr), 3 * dpr);
      }
    }
  }

  // the latency budget, as on the Latency graph
  g.save(); g.setLineDash([5 * dpr, 4 * dpr]);
  g.strokeStyle = COL.warn;
  g.beginPath(); g.moveTo(PL, Y(o.budget)); g.lineTo(PL + w, Y(o.budget)); g.stroke();
  g.font = `${9.5 * dpr}px ui-monospace, Menlo, monospace`;
  const lab = String(o.budget);
  const lw = g.measureText(lab).width;
  g.fillStyle = COL.panel;              // the bars sit under it; keep it legible
  g.fillRect(PL + 2 * dpr, Y(o.budget) - 14 * dpr, lw + 5 * dpr, 11 * dpr);
  g.fillStyle = COL.warn;
  g.fillText(lab, PL + 4 * dpr, Y(o.budget) - 5 * dpr);
  g.restore();

  g.fillStyle = COL.faint;
  g.font = `${10 * dpr}px ui-monospace, Menlo, monospace`;
  g.textAlign = 'right';
  [hi, hi / 2, 0].forEach((v) => g.fillText(v.toFixed(0), PL - 6 * dpr, Y(v) + 3.5 * dpr));
  g.textAlign = 'left';
  const every = Math.max(1, Math.round(n / 6));
  const t0 = rows[0].t || 0;
  for (let i = d0; i <= d1; i += every) {
    if (rows[i].t) g.fillText(`${(rows[i].t - t0).toFixed(1)}s`, X(i) - 8 * dpr, H - 7 * dpr);
  }

  if (o.hover != null && o.hover >= d0 && o.hover <= d1) {
    g.strokeStyle = 'rgba(255,255,255,0.55)'; g.lineWidth = 1 * dpr;
    g.strokeRect(X(o.hover) - 1 * dpr, Y(rows[o.hover].total) - 1 * dpr, bw + 2 * dpr, Y(0) - Y(rows[o.hover].total) + 2 * dpr);
  }
}

export default function StageChart({ records, budget = 250, domain = null, hover = null, onHover, height = 196 }) {
  const canvas = useRef(null);
  const rows = stageRows(records);

  const redraw = useCallback(() => {
    if (canvas.current) draw(canvas.current, rows, { budget, domain, hover });
  }, [rows, budget, domain, hover]);
  useEffect(() => { redraw(); }, [redraw]);
  useEffect(() => {
    if (!canvas.current || typeof ResizeObserver === 'undefined') return undefined;
    const ro = new ResizeObserver(() => redraw());
    ro.observe(canvas.current);
    return () => ro.disconnect();
  }, [redraw]);

  const pick = (e) => {
    const box = e.currentTarget.getBoundingClientRect();
    const d0 = domain ? domain[0] : 0, d1 = domain ? domain[1] : rows.length - 1;
    const PL = 46, PR = 10;
    const f = (e.clientX - box.left - PL) / Math.max(1, box.width - PL - PR);
    return Math.max(d0, Math.min(d1, d0 + Math.floor(f * (d1 - d0 + 1))));
  };

  return (
    <div style={{ position: 'relative', height }}>
      <canvas ref={canvas}
              style={{ position: 'absolute', inset: 0, width: '100%', height: '100%', cursor: 'crosshair' }}
              onPointerMove={(e) => rows.length && onHover && onHover(pick(e))}
              onPointerLeave={() => onHover && onHover(null)} />
    </div>
  );
}

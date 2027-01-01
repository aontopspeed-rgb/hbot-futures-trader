import React from "react";

interface Point {
  ts: string;
  equity: number;
}

interface Props {
  points: Point[];
  title?: string;
}

export const EquityChart: React.FC<Props> = ({ points, title = "Equity Curve ($)" }) => {
  if (!points || points.length < 2) {
    return (
      <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4 flex items-center justify-center h-56 text-xs text-slate-500">
        ยังไม่มีข้อมูลกราฟ Equity เพียงพอ
      </div>
    );
  }

  const values = points.map((p) => p.equity);
  const minVal = Math.min(...values) * 0.997;
  const maxVal = Math.max(...values) * 1.003;
  const range = Math.max(maxVal - minVal, 0.5);

  const w = 640;
  const h = 190;
  const coords = points.map((p, i) => {
    const x = (i / (points.length - 1)) * w;
    const y = h - ((p.equity - minVal) / range) * h;
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  });

  const last = values[values.length - 1];
  const first = values[0];
  const color = last >= first ? "#34d399" : "#fb7185";
  const fillPath = `M 0,${h} L ${coords.join(" L ")} L ${w},${h} Z`;

  return (
    <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
      <div className="flex items-center justify-between mb-2">
        <h2 className="text-sm font-semibold text-white">{title}</h2>
        <span className="text-xs text-slate-400">
          ${first.toFixed(2)} →{" "}
          <span className={last >= first ? "text-emerald-400 font-semibold" : "text-rose-400 font-semibold"}>
            ${last.toFixed(2)}
          </span>
        </span>
      </div>
      <svg viewBox={`0 0 ${w} ${h}`} className="w-full h-44 overflow-visible">
        <path d={fillPath} fill={color} opacity="0.10" />
        <polyline fill="none" stroke={color} strokeWidth="2.2" points={coords.join(" ")} />
      </svg>
      <div className="mt-1 flex justify-between text-[11px] text-slate-500">
        <span>{points[0].ts}</span>
        <span>{points[points.length - 1].ts}</span>
      </div>
    </div>
  );
};

import React, { useEffect, useMemo, useRef, useState } from "react";
import { Check, Code2, Copy, Eye } from "lucide-react";
import { copyToClipboard } from "../../platform/adapter";

export interface LazyChartBlockProps {
  spec: string;
  variant?: "chart" | "echarts";
  closed?: boolean;
}

interface SimpleChartPoint {
  label: string;
  value: number;
}

interface SimpleChartSpec {
  type: "bar" | "line" | "pie";
  title?: string;
  unit?: string;
  points: SimpleChartPoint[];
}

const CHART_PALETTE = [
  "var(--chart-stdio)",
  "var(--chart-http)",
  "var(--chart-amber)",
  "var(--chart-block)",
  "var(--accent)",
  "#10B981",
  "#8B5CF6",
];

function parseSimpleChartSpec(obj: Record<string, unknown>): SimpleChartSpec | null {
  const rawType = typeof obj.type === "string" ? obj.type.toLowerCase().trim() : "";
  if (rawType !== "bar" && rawType !== "line" && rawType !== "pie") {
    return null;
  }
  const title = typeof obj.title === "string" ? obj.title : undefined;
  const unit = typeof obj.unit === "string" ? obj.unit : undefined;
  const points: SimpleChartPoint[] = [];

  if (Array.isArray(obj.data)) {
    for (let i = 0; i < obj.data.length; i += 1) {
      const item = obj.data[i];
      if (typeof item === "number" && Number.isFinite(item)) {
        const label =
          Array.isArray(obj.labels) && typeof obj.labels[i] === "string"
            ? (obj.labels[i] as string)
            : `#${i + 1}`;
        points.push({ label, value: item });
      } else if (item && typeof item === "object") {
        const rec = item as Record<string, unknown>;
        const rawVal = rec.value ?? rec.y ?? rec.count;
        const val = typeof rawVal === "number" ? rawVal : Number(rawVal);
        const rawLabel = rec.label ?? rec.name ?? rec.x ?? rec.category ?? `#${i + 1}`;
        if (Number.isFinite(val)) {
          points.push({ label: String(rawLabel), value: val });
        }
      }
    }
  } else if (Array.isArray(obj.labels) && Array.isArray(obj.values)) {
    const len = Math.min(obj.labels.length, obj.values.length);
    for (let i = 0; i < len; i += 1) {
      const val = Number(obj.values[i]);
      if (Number.isFinite(val)) {
        points.push({ label: String(obj.labels[i]), value: val });
      }
    }
  }

  if (points.length === 0) return null;
  return { type: rawType, title, unit, points };
}

function sanitizeEChartsOption(raw: Record<string, unknown>): Record<string, unknown> {
  const unwrapped =
    raw.option && typeof raw.option === "object" && !Array.isArray(raw.option)
      ? (raw.option as Record<string, unknown>)
      : raw;
  const clone: Record<string, unknown> = { ...unwrapped, backgroundColor: "transparent" };
  // Enforce richText tooltips so untrusted formatter strings cannot inject HTML DOM nodes
  if (clone.tooltip && typeof clone.tooltip === "object" && !Array.isArray(clone.tooltip)) {
    const tt = { ...(clone.tooltip as Record<string, unknown>) };
    if (typeof tt.formatter === "string" && tt.formatter.includes("<")) {
      delete tt.formatter;
    }
    tt.renderMode = "richText";
    clone.tooltip = tt;
  }
  return clone;
}

const SimpleSvgChart: React.FC<{ chart: SimpleChartSpec }> = ({ chart }) => {
  const [activeIdx, setActiveIdx] = useState<number | null>(null);
  const { points, type, unit } = chart;

  if (type === "pie") {
    const total = points.reduce((acc, p) => acc + Math.max(0, p.value), 0) || 1;
    const cx = 110;
    const cy = 100;
    const r = 74;
    let angle = -Math.PI / 2;
    const slices = points.map((p, idx) => {
      const val = Math.max(0, p.value);
      const frac = val / total;
      const sweep = frac * Math.PI * 2;
      const startAngle = angle;
      const endAngle = angle + sweep;
      angle = endAngle;
      const x1 = cx + r * Math.cos(startAngle);
      const y1 = cy + r * Math.sin(startAngle);
      const x2 = cx + r * Math.cos(endAngle);
      const y2 = cy + r * Math.sin(endAngle);
      const largeArc = sweep > Math.PI ? 1 : 0;
      const d =
        frac >= 0.9999
          ? `M ${cx} ${cy - r} A ${r} ${r} 0 1 1 ${cx - 0.01} ${cy - r} Z`
          : `M ${cx} ${cy} L ${x1.toFixed(2)} ${y1.toFixed(2)} A ${r} ${r} 0 ${largeArc} 1 ${x2.toFixed(2)} ${y2.toFixed(2)} Z`;
      return {
        ...p,
        idx,
        pct: (frac * 100).toFixed(1),
        color: CHART_PALETTE[idx % CHART_PALETTE.length],
        d,
      };
    });

    return (
      <div className="flex flex-col items-center gap-4 bg-[var(--chart-plot-bg)] p-4 sm:flex-row sm:justify-around">
        <svg viewBox="0 0 220 200" className="h-44 w-48 shrink-0 select-none" role="img" aria-label={chart.title || "饼图"}>
          {slices.map((s) => (
            <path
              key={s.idx}
              d={s.d}
              fill={s.color}
              stroke="var(--bg-surface)"
              strokeWidth="2"
              opacity={activeIdx === null || activeIdx === s.idx ? 1 : 0.45}
              className="cursor-pointer transition-opacity"
              onMouseEnter={() => setActiveIdx(s.idx)}
              onMouseLeave={() => setActiveIdx(null)}
            />
          ))}
        </svg>
        <div className="grid w-full max-w-xs gap-1.5 text-xs">
          {slices.map((s) => (
            <div
              key={s.idx}
              onMouseEnter={() => setActiveIdx(s.idx)}
              onMouseLeave={() => setActiveIdx(null)}
              className={`flex items-center justify-between gap-2 rounded-md px-2 py-1 ${
                activeIdx === s.idx ? "bg-[var(--bg-muted)]" : ""
              }`}
            >
              <span className="flex min-w-0 items-center gap-2">
                <span className="h-2.5 w-2.5 shrink-0 rounded-xs" style={{ backgroundColor: s.color }} />
                <span className="truncate text-[var(--ink-primary)]">{s.label}</span>
              </span>
              <span className="shrink-0 font-mono text-[11px] text-[var(--ink-secondary)]">
                {s.value}
                {unit || ""} ({s.pct}%)
              </span>
            </div>
          ))}
        </div>
      </div>
    );
  }

  // Bar / Line chart SVG
  const W = 560;
  const H = 220;
  const LEFT = 48;
  const RIGHT = 540;
  const TOP = 20;
  const BOT = 182;
  const plotW = RIGHT - LEFT;
  const plotH = BOT - TOP;

  const maxVal = Math.max(1, ...points.map((p) => p.value));
  const minVal = Math.min(0, ...points.map((p) => p.value));
  const span = Math.max(1e-6, maxVal - minVal);
  const yAt = (v: number) => BOT - ((v - minVal) / span) * plotH;
  const zeroY = yAt(0);
  const stepX = plotW / Math.max(1, points.length);
  const xCenter = (idx: number) =>
    type === "line" && points.length > 1
      ? LEFT + (idx / (points.length - 1)) * plotW
      : LEFT + idx * stepX + stepX / 2;

  const linePoints = points.map((p, idx) => `${xCenter(idx).toFixed(1)},${yAt(p.value).toFixed(1)}`).join(" ");
  const focused = activeIdx !== null ? points[activeIdx] : null;

  return (
    <div className="bg-[var(--chart-plot-bg)] px-3 pt-2 pb-3">
      <div className="mb-1 flex h-5 items-center justify-between text-[11px] text-[var(--ink-muted)]">
        <span>
          {focused ? (
            <span className="font-mono text-[var(--ink-primary)]">
              {focused.label}: <strong>{focused.value}</strong>
              {unit || ""}
            </span>
          ) : (
            "悬停查看数值"
          )}
        </span>
        {unit && <span className="font-mono">单位：{unit}</span>}
      </div>
      <svg viewBox={`0 0 ${W} ${H}`} className="h-52 w-full select-none" role="img" aria-label={chart.title || "统计图表"}>
        {[0, 0.25, 0.5, 0.75, 1].map((ratio) => {
          const val = minVal + span * ratio;
          const y = yAt(val);
          return (
            <g key={ratio}>
              <line
                x1={LEFT}
                y1={y}
                x2={RIGHT}
                y2={y}
                stroke={ratio === 0 ? "var(--chart-axis)" : "var(--chart-grid-major)"}
                strokeWidth="1"
                strokeDasharray={ratio === 0 ? undefined : "3 3"}
              />
              {(ratio === 0 || ratio === 0.5 || ratio === 1) && (
                <text
                  x={LEFT - 6}
                  y={y + 4}
                  textAnchor="end"
                  fill="var(--ink-muted)"
                  fontSize="10.5"
                  fontFamily="var(--font-mono)"
                >
                  {Number.isInteger(val) ? val : val.toFixed(1)}
                </text>
              )}
            </g>
          );
        })}

        {type === "bar" &&
          points.map((p, idx) => {
            const bw = Math.min(36, Math.max(10, stepX * 0.55));
            const cx = xCenter(idx);
            const yVal = yAt(p.value);
            const topY = Math.min(zeroY, yVal);
            const h = Math.max(2, Math.abs(zeroY - yVal));
            return (
              <g
                key={idx}
                className="cursor-pointer"
                onMouseEnter={() => setActiveIdx(idx)}
                onMouseLeave={() => setActiveIdx(null)}
              >
                <rect
                  x={cx - bw / 2}
                  y={topY}
                  width={bw}
                  height={h}
                  rx="3"
                  fill={CHART_PALETTE[idx % CHART_PALETTE.length]}
                  opacity={activeIdx === null || activeIdx === idx ? 0.92 : 0.45}
                />
              </g>
            );
          })}

        {type === "line" && (
          <g>
            <polyline
              points={linePoints}
              fill="none"
              stroke="var(--chart-stdio)"
              strokeWidth="2.2"
              strokeLinejoin="round"
              strokeLinecap="round"
            />
            {points.map((p, idx) => (
              <circle
                key={idx}
                cx={xCenter(idx)}
                cy={yAt(p.value)}
                r={activeIdx === idx ? 5 : 3.5}
                fill="var(--chart-stdio)"
                stroke="var(--bg-surface)"
                strokeWidth="1.5"
                className="cursor-pointer"
                onMouseEnter={() => setActiveIdx(idx)}
                onMouseLeave={() => setActiveIdx(null)}
              />
            ))}
          </g>
        )}

        {points.map((p, idx) => {
          const skip = points.length > 10 && idx % Math.ceil(points.length / 8) !== 0;
          if (skip) return null;
          return (
            <text
              key={`lbl-${idx}`}
              x={xCenter(idx)}
              y={BOT + 16}
              textAnchor="middle"
              fill="var(--ink-muted)"
              fontSize="10.5"
              fontFamily="var(--font-sans)"
            >
              {p.label.length > 10 ? `${p.label.slice(0, 9)}…` : p.label}
            </text>
          );
        })}
      </svg>
    </div>
  );
};

let echartsInitPromise: Promise<typeof import("echarts/core")> | null = null;

async function loadEChartsCore() {
  if (!echartsInitPromise) {
    echartsInitPromise = (async () => {
      const [echarts, charts, components, renderers] = await Promise.all([
        import("echarts/core"),
        import("echarts/charts"),
        import("echarts/components"),
        import("echarts/renderers"),
      ]);
      echarts.use([
        charts.BarChart,
        charts.LineChart,
        charts.PieChart,
        charts.ScatterChart,
        charts.RadarChart,
        charts.FunnelChart,
        charts.GaugeChart,
        charts.HeatmapChart,
        components.TitleComponent,
        components.TooltipComponent,
        components.LegendComponent,
        components.GridComponent,
        components.DatasetComponent,
        components.PolarComponent,
        components.RadarComponent,
        components.VisualMapComponent,
        renderers.CanvasRenderer,
      ]);
      return echarts;
    })();
  }
  return echartsInitPromise;
}

const EChartsCanvasView: React.FC<{ option: Record<string, unknown>; onError: (msg: string) => void }> = ({
  option,
  onError,
}) => {
  const hostRef = useRef<HTMLDivElement | null>(null);
  const [dark, setDark] = useState<boolean>(
    () => typeof document !== "undefined" && document.documentElement.classList.contains("dark"),
  );

  useEffect(() => {
    if (typeof MutationObserver === "undefined" || typeof document === "undefined") return;
    const obs = new MutationObserver(() => {
      setDark(document.documentElement.classList.contains("dark"));
    });
    obs.observe(document.documentElement, { attributes: true, attributeFilter: ["class", "data-theme"] });
    return () => obs.disconnect();
  }, []);

  useEffect(() => {
    let disposed = false;
    let instance: ReturnType<Awaited<ReturnType<typeof loadEChartsCore>>["init"]> | null = null;
    let resizeObs: ResizeObserver | null = null;

    void loadEChartsCore()
      .then((echarts) => {
        if (disposed || !hostRef.current) return;
        instance = echarts.init(hostRef.current, dark ? "dark" : undefined, { renderer: "canvas" });
        instance.setOption(sanitizeEChartsOption(option), true);
        if (typeof ResizeObserver !== "undefined") {
          resizeObs = new ResizeObserver(() => {
            instance?.resize();
          });
          resizeObs.observe(hostRef.current);
        }
      })
      .catch((err) => {
        if (!disposed) {
          onError(err instanceof Error ? err.message : "ECharts 渲染失败");
        }
      });

    return () => {
      disposed = true;
      resizeObs?.disconnect();
      instance?.dispose();
    };
  }, [option, dark, onError]);

  return <div ref={hostRef} className="h-72 w-full bg-[var(--chart-plot-bg)]" />;
};

export const LazyChartBlock: React.FC<LazyChartBlockProps> = ({ spec, variant = "chart", closed = true }) => {
  const [showSource, setShowSource] = useState(false);
  const [copied, setCopied] = useState(false);
  const [runtimeErr, setRuntimeErr] = useState<string | null>(null);

  const parsed = useMemo(() => {
    if (!closed || !spec.trim()) return { ok: false as const, error: "" };
    try {
      const obj = JSON.parse(spec) as unknown;
      if (!obj || typeof obj !== "object" || Array.isArray(obj)) {
        return { ok: false as const, error: "图表配置必须为 JSON 对象" };
      }
      return { ok: true as const, obj: obj as Record<string, unknown> };
    } catch (e) {
      return { ok: false as const, error: e instanceof Error ? e.message : "JSON 语法错误" };
    }
  }, [spec, closed]);

  const simpleSpec = useMemo(() => {
    if (!parsed.ok || variant === "echarts") return null;
    if ("series" in parsed.obj || "option" in parsed.obj || "xAxis" in parsed.obj) {
      return null;
    }
    return parseSimpleChartSpec(parsed.obj);
  }, [parsed, variant]);

  const title = useMemo(() => {
    if (!parsed.ok) return undefined;
    if (typeof parsed.obj.title === "string") return parsed.obj.title;
    if (
      parsed.obj.title &&
      typeof parsed.obj.title === "object" &&
      typeof (parsed.obj.title as Record<string, unknown>).text === "string"
    ) {
      return (parsed.obj.title as Record<string, unknown>).text as string;
    }
    return undefined;
  }, [parsed]);

  const handleCopy = () => {
    void copyToClipboard(spec).then((ok) => {
      if (ok) {
        setCopied(true);
        setTimeout(() => setCopied(false), 1500);
      }
    });
  };

  return (
    <div className="overflow-hidden rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)]">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-subtle)] bg-[var(--bg-muted)]/60 px-3 py-1.5 text-[11px] text-[var(--ink-muted)]">
        <div className="flex items-center gap-2">
          <span className="font-mono font-semibold uppercase tracking-wide text-[var(--ink-secondary)]">
            {variant === "echarts" || (!simpleSpec && parsed.ok) ? "ECharts" : "Chart"}
          </span>
          {title && <span className="font-medium text-[var(--ink-primary)]">{title}</span>}
        </div>
        <div className="flex items-center gap-1">
          <button
            type="button"
            onClick={() => setShowSource((v) => !v)}
            className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10.5px] text-[var(--ink-secondary)] hover:bg-[var(--bg-surface)] hover:text-[var(--ink-primary)]"
          >
            {showSource ? <Eye className="h-3 w-3" /> : <Code2 className="h-3 w-3" />}
            <span>{showSource ? "图表" : "源码"}</span>
          </button>
          <button
            type="button"
            onClick={handleCopy}
            className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10.5px] text-[var(--ink-secondary)] hover:bg-[var(--bg-surface)] hover:text-[var(--ink-primary)]"
          >
            {copied ? <Check className="h-3 w-3 text-emerald-500" /> : <Copy className="h-3 w-3" />}
            <span>{copied ? "已复制" : "复制"}</span>
          </button>
        </div>
      </div>

      {!closed ? (
        <pre className="overflow-x-auto p-3 font-mono text-[12px] leading-relaxed text-[var(--ink-secondary)]">
          <code>{spec}</code>
        </pre>
      ) : showSource ? (
        <pre className="overflow-x-auto p-3 font-mono text-[12px] leading-relaxed text-[var(--ink-primary)]">
          <code>{spec}</code>
        </pre>
      ) : !parsed.ok || runtimeErr ? (
        <div className="space-y-2 p-3">
          <div className="rounded-lg border border-amber-300/80 bg-amber-50/70 px-2.5 py-1.5 text-[11px] text-amber-900 dark:border-amber-700/70 dark:bg-amber-950/35 dark:text-amber-200">
            图表配置回退为源码：{runtimeErr || parsed.error}
          </div>
          <pre className="overflow-x-auto rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-2.5 font-mono text-[12px] leading-relaxed text-[var(--ink-primary)]">
            <code>{spec}</code>
          </pre>
        </div>
      ) : simpleSpec ? (
        <SimpleSvgChart chart={simpleSpec} />
      ) : (
        <EChartsCanvasView option={parsed.obj} onError={setRuntimeErr} />
      )}
    </div>
  );
};

export default LazyChartBlock;

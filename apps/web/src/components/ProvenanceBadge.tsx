"use client";

import React from "react";

const PROVENANCE_META: Record<
  string,
  { label: string; color: string; description: string }
> = {
  measured: {
    label: "Measured",
    color: "var(--prov-measured)",
    description: "Deterministic browser or HTTP instrumentation measurement.",
  },
  reproduced: {
    label: "Reproduced",
    color: "var(--prov-reproduced)",
    description: "Verified via zero-LLM deterministic replay across fresh contexts.",
  },
  observed: {
    label: "Observed",
    color: "var(--prov-observed)",
    description: "Captured with evidence during execution; intermittent or single occurrence.",
  },
  synthetic_behavioral: {
    label: "Synthetic Behavioral",
    color: "var(--prov-synthetic)",
    description:
      "AI persona observation under mechanically enforced constraints. Not equivalent to human conversion data.",
  },
  human_validated: {
    label: "Human / Field",
    color: "var(--prov-human)",
    description: "Corroborated by Chrome UX Report field telemetry or consenting human participants.",
  },
};

const SEVERITY_COLORS: Record<string, { bg: string; fg: string; border: string }> = {
  critical: {
    bg: "color-mix(in srgb, #f43f5e 14%, transparent)",
    fg: "#fb7185",
    border: "color-mix(in srgb, #f43f5e 38%, transparent)",
  },
  high: {
    bg: "color-mix(in srgb, #f97316 14%, transparent)",
    fg: "#fb923c",
    border: "color-mix(in srgb, #f97316 38%, transparent)",
  },
  medium: {
    bg: "color-mix(in srgb, #f59e0b 14%, transparent)",
    fg: "#fbbf24",
    border: "color-mix(in srgb, #f59e0b 38%, transparent)",
  },
  low: {
    bg: "color-mix(in srgb, #06b6d4 14%, transparent)",
    fg: "#22d3ee",
    border: "color-mix(in srgb, #06b6d4 38%, transparent)",
  },
  info: {
    bg: "color-mix(in srgb, #64748b 14%, transparent)",
    fg: "#94a3b8",
    border: "color-mix(in srgb, #64748b 38%, transparent)",
  },
};

export function ProvenanceBadge({ provenance }: { provenance: string }) {
  const meta = PROVENANCE_META[provenance] || {
    label: provenance,
    color: "var(--text-secondary)",
    description: "Evidence provenance classification",
  };
  return (
    <span
      title={meta.description}
      className="inline-flex items-center gap-1.5 rounded px-2 py-0.5 text-xs font-medium"
      style={{
        border: `1px solid color-mix(in srgb, ${meta.color} 38%, transparent)`,
        backgroundColor: `color-mix(in srgb, ${meta.color} 12%, transparent)`,
        color: meta.color,
      }}
    >
      <span
        className="h-1.5 w-1.5 rounded-full"
        style={{ backgroundColor: meta.color }}
        aria-hidden="true"
      />
      {meta.label}
    </span>
  );
}

export function SeverityBadge({ severity }: { severity: string }) {
  const key = severity.toLowerCase();
  const style = SEVERITY_COLORS[key] || SEVERITY_COLORS.info;
  return (
    <span
      className="inline-flex items-center rounded px-2 py-0.5 text-xs font-medium capitalize"
      style={{
        backgroundColor: style.bg,
        color: style.fg,
        border: `1px solid ${style.border}`,
      }}
    >
      {key}
    </span>
  );
}

export function ConfidenceMeter({ confidence }: { confidence: number }) {
  const pct = Math.round(Math.max(0, Math.min(1, confidence)) * 100);
  return (
    <span
      className="inline-flex items-center gap-1.5 font-mono text-xs text-[var(--text-secondary)]"
      title={`Independent verification confidence: ${pct}%`}
    >
      <span className="h-1.5 w-10 overflow-hidden rounded-sm bg-[var(--bg-elevated)]">
        <span
          className="block h-full bg-[var(--accent)]"
          style={{ width: `${pct}%` }}
        />
      </span>
      {pct}%
    </span>
  );
}

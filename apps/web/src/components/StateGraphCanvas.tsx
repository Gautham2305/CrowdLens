"use client";

import React, { useMemo } from "react";
import {
  Background,
  Controls,
  Edge,
  MarkerType,
  Node,
  ReactFlow,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";

export interface StateNodeData {
  state_signature: string;
  url: string;
  title: string;
  element_count?: number;
  understanding?: { page_type?: string };
}

export interface GraphEdgeData {
  from: string;
  to: string;
  label?: string;
}

export interface ActiveAgentMarker {
  persona_id: string;
  persona_name: string;
  state_signature: string;
  frustration: number;
}

export function StateGraphCanvas({
  states,
  edges,
  activeAgents = [],
}: {
  states: StateNodeData[];
  edges: GraphEdgeData[];
  activeAgents?: ActiveAgentMarker[];
}) {
  const { rfNodes, rfEdges } = useMemo(() => {
    const agentsBySig: Record<string, ActiveAgentMarker[]> = {};
    for (const a of activeAgents) {
      if (!agentsBySig[a.state_signature]) agentsBySig[a.state_signature] = [];
      agentsBySig[a.state_signature].push(a);
    }

    const cols = Math.max(2, Math.ceil(Math.sqrt(Math.max(1, states.length))));
    const nodes: Node[] = states.map((st, idx) => {
      const col = idx % cols;
      const row = Math.floor(idx / cols);
      const here = agentsBySig[st.state_signature] || [];
      let shortPath = st.url;
      try {
        shortPath = new URL(st.url).pathname || "/";
      } catch {
        shortPath = st.url;
      }

      return {
        id: st.state_signature,
        position: { x: col * 260 + 24, y: row * 145 + 24 },
        data: {
          label: (
            <div className="min-w-[205px] text-left">
              <div className="flex items-center justify-between gap-2">
                <span className="truncate font-mono text-[11px] text-[var(--accent)]">
                  {shortPath}
                </span>
                <span className="font-mono text-[10px] text-[var(--text-muted)]">
                  {st.understanding?.page_type || "view"}
                </span>
              </div>
              <div className="mt-0.5 truncate text-xs font-medium text-[var(--text-primary)]">
                {st.title || shortPath}
              </div>
              {here.length > 0 && (
                <div className="mt-2 flex flex-wrap gap-1">
                  {here.slice(0, 6).map((agent) => (
                    <span
                      key={agent.persona_id}
                      title={`${agent.persona_name} (frustration ${agent.frustration.toFixed(2)})`}
                      className="inline-flex items-center rounded px-1.5 py-0.5 font-mono text-[10px] font-medium text-white"
                      style={{
                        backgroundColor:
                          agent.frustration >= 0.7
                            ? "var(--prov-reproduced)"
                            : agent.frustration >= 0.35
                              ? "var(--prov-observed)"
                              : "var(--accent)",
                      }}
                    >
                      {agent.persona_name.slice(0, 3)}
                    </span>
                  ))}
                  {here.length > 6 && (
                    <span className="font-mono text-[10px] text-[var(--text-secondary)]">
                      +{here.length - 6}
                    </span>
                  )}
                </div>
              )}
            </div>
          ),
        },
        style: {
          background: "var(--bg-surface)",
          color: "var(--text-primary)",
          border:
            here.length > 0
              ? "1.5px solid var(--accent)"
              : "1px solid var(--border-subtle)",
          borderRadius: 6,
          padding: "8px 10px",
          width: 220,
        },
      };
    });

    const nodeIds = new Set(states.map((s) => s.state_signature));
    const seenEdges = new Set<string>();
    const flowEdges: Edge[] = [];
    edges.forEach((e, i) => {
      const key = `${e.from}->${e.to}`;
      if (!nodeIds.has(e.from) || !nodeIds.has(e.to) || seenEdges.has(key)) return;
      seenEdges.add(key);
      flowEdges.push({
        id: `e-${i}-${key}`,
        source: e.from,
        target: e.to,
        label: e.label ? e.label.slice(0, 22) : undefined,
        markerEnd: { type: MarkerType.ArrowClosed, width: 14, height: 14, color: "#64748b" },
        style: { stroke: "#475569", strokeWidth: 1.25 },
        labelStyle: { fill: "#93a3b8", fontSize: 10, fontFamily: "IBM Plex Mono, monospace" },
        labelBgStyle: { fill: "var(--bg-canvas)", fillOpacity: 0.9 },
      });
    });

    return { rfNodes: nodes, rfEdges: flowEdges };
  }, [states, edges, activeAgents]);

  if (states.length === 0) {
    return (
      <div className="flex h-72 items-center justify-center rounded border border-dashed border-[var(--border-subtle)] text-xs text-[var(--text-muted)]">
        Awaiting application state discovery...
      </div>
    );
  }

  return (
    <div className="h-[360px] w-full overflow-hidden rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)]">
      <ReactFlow nodes={rfNodes} edges={rfEdges} fitView proOptions={{ hideAttribution: true }}>
        <Background gap={20} size={1} color="var(--border-subtle)" />
        <Controls showInteractive={false} />
      </ReactFlow>
    </div>
  );
}

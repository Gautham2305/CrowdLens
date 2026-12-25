import React from "react";
import { Check } from "lucide-react";
import { plural } from "@/lib/format";

export interface Lane {
  id: string;
  who: React.ReactNode;
  about?: React.ReactNode;
  steps: number;
  state: "reached" | "stopped" | "ended" | "moving" | "waiting";
  result: React.ReactNode;
}

/** One lane per visitor, one piece of line per step. Every number is in the text too, so nothing depends on the drawing. */
export function CrowdBoard({ lanes, label, play = false }: { lanes: Lane[]; label: string; play?: boolean }) {
  const longest = Math.max(1, ...lanes.map((lane) => lane.steps));
  return (
    <ol className={`board ${play ? "board-play" : ""}`} aria-label={label}>
      {lanes.map((lane) => (
        <li key={lane.id} className={`lane lane-${lane.state}`} style={{ "--steps": lane.steps, "--way": `${(lane.steps / longest) * 100}%` } as React.CSSProperties}>
          <div className="min-w-0"><span className="font-semibold">{lane.who}</span>{lane.about && <span className="hint mt-0 block">{lane.about}</span>}</div>
          <div className="lane-track" aria-hidden>
            {lane.steps > 0 && <span className="lane-line" />}
            <span className="lane-end">{lane.state === "reached" && <Check className="h-3.5 w-3.5" strokeWidth={3.5} />}</span>
          </div>
          <div className="lane-result min-w-0 text-sm">
            <span className="lane-word">{lane.result}</span>
            {lane.steps > 0 && <span className="hint mt-0 block">{plural(lane.steps, "step")}</span>}
          </div>
        </li>
      ))}
    </ol>
  );
}

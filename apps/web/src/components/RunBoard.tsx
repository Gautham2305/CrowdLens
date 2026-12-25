"use client";

import React, { useState } from "react";
import Link from "next/link";
import { CrowdBoard, type Lane } from "@/components/CrowdBoard";
import { Button, Empty } from "@/components/ui";
import { words } from "@/lib/format";
import { type RunDetail, runStatus, visitResult } from "@/lib/runs";

const SHOWN = 8;
const ORDER = { stopped: 0, ended: 1, moving: 2, waiting: 3, reached: 4 };

/** The visitors of one run, first those that need a look. While it goes on, `now` holds the latest step of each persona. */
export function RunBoard({ run, now }: { run: RunDetail; now?: Map<string, { step_index: number; action_type: string }> }) {
  const [all, setAll] = useState(false);
  const finished = runStatus(run.status).finished;
  if (!run.personas?.length) return <Empty title={finished ? "No persona took part" : "They start after the site has been read"} />;
  const sessions = new Map(run.sessions?.map((session) => [session.persona_id, session]));
  const lanes = run.personas.map((persona): Lane => {
    const session = sessions.get(persona.id);
    const step = now?.get(persona.id);
    const lane = { id: persona.id, who: persona.name, about: persona.mission?.title };
    if (!session) {
      return step && !finished ? { ...lane, steps: step.step_index + 1, state: "moving", result: words(step.action_type) }
        : { ...lane, steps: 0, state: "waiting", result: finished ? "No result" : "Waiting" };
    }
    const { state, result, place } = visitResult(session);
    return {
      ...lane, state, steps: session.step_count, result: <>{result}{place && <span className="hint mt-0 block font-normal">On “{place}”</span>}</>,
      who: finished ? <Link className="hover:underline" href={`/runs/${run.id}/agents/${session.id}`}>{persona.name}</Link> : persona.name,
    };
  });
  if (finished) lanes.sort((a, b) => ORDER[a.state] - ORDER[b.state]);
  const short = finished && !all && lanes.length > SHOWN + 2;
  return (
    <>
      <CrowdBoard lanes={short ? lanes.slice(0, SHOWN) : lanes} label="Personas" />
      {short && <Button className="mt-4" onClick={() => setAll(true)}>Show all {lanes.length} personas</Button>}
    </>
  );
}

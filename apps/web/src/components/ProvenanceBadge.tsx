"use client";

import React from "react";
import { Badge } from "@/components/ui";
import { words } from "@/lib/format";

type Tone = "neutral" | "good" | "warn" | "bad" | "info";

/** What a finding may claim. The API decides it; this only gives it words. */
const DISPOSITIONS: Record<string, { label: string; tone: Tone; about: string }> = {
  confirmed_defect: { label: "Confirmed defect", tone: "bad", about: "A second, independent check in fresh browsers saw the same defect." },
  reproduced_candidate: { label: "Repeated, not confirmed", tone: "warn", about: "The same check found it again. No independent check has confirmed it." },
  unconfirmed_candidate: { label: "Not confirmed", tone: "neutral", about: "Seen once. Check it before you act." },
  advisory: { label: "Advice", tone: "info", about: "A good practice that is missing. It is not a defect." },
  qualitative_observation: { label: "Persona observation", tone: "info", about: "What simulated visitors met. Real people can differ." },
  measurement: { label: "Measurement", tone: "info", about: "A value from our lab, on our network and hardware." },
  testing_limitation: { label: "Could not test", tone: "neutral", about: "Something stopped the test. It says nothing about the site." },
};
export const DISPOSITION_KEYS = Object.keys(DISPOSITIONS);
export const dispositionName = (key?: string) => DISPOSITIONS[key ?? ""]?.label ?? words(key);
export const dispositionAbout = (key?: string) => DISPOSITIONS[key ?? ""]?.about ?? "";

const CHECKS: Record<string, string> = {
  independently_verified: "Confirmed by a second check", contradicted: "The second check disagreed", unconfirmed: "The second check could not decide",
  policy_blocked: "The second check was not allowed there", unsupported: "No second check exists for this kind", budget_exhausted: "No second check: the run's limit was reached",
  not_attempted: "No second check", legacy_evidence: "Made by an older version", verification_unavailable: "The signature could not be checked",
};
export const checkName = (key?: string) => CHECKS[key ?? ""] ?? words(key);

export const DispositionBadge = ({ value }: { value?: string }) =>
  <Badge tone={DISPOSITIONS[value ?? ""]?.tone ?? "neutral"}>{dispositionName(value)}</Badge>;

const SEVERITIES: Record<string, Tone> = { critical: "bad", high: "bad", medium: "warn", low: "info" };
export const SeverityBadge = ({ severity }: { severity: string }) =>
  <Badge tone={SEVERITIES[severity] ?? "neutral"}>{severity === "unrated" ? "Not rated" : words(severity)}</Badge>;

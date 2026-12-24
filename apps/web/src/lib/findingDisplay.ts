// Display only the verification status returned by the signed V2 publication path.
// Old "confirmed" rows recorded a replay by the original detector.
export interface PublishedFinding {
  contract_version?: number;
  disposition?: string;
  independent_verification?: string;
  replay_status?: string;
  confidence: number | null;
  severity: string;
}

const candidates = new Set(["unconfirmed_candidate", "reproduced_candidate", "qualitative_observation",
  "advisory", "measurement", "testing_limitation"]);

export function findingDisplay<T extends PublishedFinding>(
  run: { contract_version?: number; manifest_verified?: boolean }, row: T,
) {
  const current = run.contract_version === 2 && row.contract_version === 2;
  const signed = current && run.manifest_verified === true;
  const confirmed = signed && row.disposition === "confirmed_defect"
    && row.independent_verification === "independently_verified" && row.replay_status === "reproduced";
  const fallback = signed && row.replay_status === "reproduced"
    ? "reproduced_candidate" : "unconfirmed_candidate";
  const disposition = confirmed ? "confirmed_defect" :
    row.disposition && candidates.has(row.disposition) && row.disposition !== "reproduced_candidate"
      ? row.disposition : fallback;
  return {
    ...row, disposition, confidence: null,
    severity: confirmed ? row.severity : "unrated",
    independent_verification: !current ? "legacy_evidence" : !signed ? "verification_unavailable"
      : !confirmed && row.independent_verification === "independently_verified"
        ? "unconfirmed" : row.independent_verification,
  };
}

/** Three visitors: one stopped early, one arrived, one is on the way. */
export function BrandMark() {
  return (
    <span className="inline-flex items-center gap-2.5 text-lg font-bold text-[var(--text-primary)]">
      <svg width="26" height="22" viewBox="0 0 26 22" fill="none" aria-hidden="true">
        <path d="M0 3h9M0 11h17M0 19h13" stroke="currentColor" strokeWidth="3" />
        <path d="M10.5 0v6" stroke="var(--bad)" strokeWidth="3" />
        <circle cx="21" cy="11" r="4.5" fill="var(--good)" />
      </svg>
      CrowdLens
    </span>
  );
}

"use client";

import React, { useId, useRef } from "react";
import Link from "next/link";

type Tone = "neutral" | "good" | "warn" | "bad" | "info";
type Variant = "primary" | "secondary" | "danger" | "quiet";

export function Button({ variant = "secondary", busy, children, className = "", disabled, ...rest }:
  React.ButtonHTMLAttributes<HTMLButtonElement> & { variant?: Variant; busy?: boolean }) {
  return (
    <button type="button" {...rest} disabled={disabled || busy} aria-busy={busy || undefined} className={`btn btn-${variant} ${className}`}>
      {children}
    </button>
  );
}

export function ButtonLink({ variant = "secondary", className = "", ...rest }: React.ComponentProps<typeof Link> & { variant?: Variant }) {
  return <Link {...rest} className={`btn btn-${variant} ${className}`} />;
}

export function Panel({ title, description, actions, children, className = "", tone }: {
  title?: React.ReactNode; description?: React.ReactNode; actions?: React.ReactNode; children?: React.ReactNode;
  className?: string; tone?: "danger";
}) {
  return (
    <section className={`panel ${tone === "danger" ? "panel-danger" : ""} ${className}`}>
      {(title || actions) && (
        <div className="panel-head">
          <div className="min-w-0">
            {title && <h2 className="panel-title">{title}</h2>}
            {description && <p className="panel-text">{description}</p>}
          </div>
          {actions && <div className="flex shrink-0 flex-wrap items-center gap-2">{actions}</div>}
        </div>
      )}
      {children}
    </section>
  );
}

/** A label, its control, and the hint or error that a screen reader reads with it. */
export function Field({ label, hint, error, children, className = "" }: {
  label: string; hint?: React.ReactNode; error?: string | null; className?: string;
  children: React.ReactElement<{ id?: string; className?: string; "aria-describedby"?: string; "aria-invalid"?: boolean }>;
}) {
  const id = useId();
  const plain = children.type === "input" || children.type === "select" || children.type === "textarea";
  return (
    <div className={className}>
      <label htmlFor={id} className="label">{label}</label>
      {React.cloneElement(children, {
        id, "aria-describedby": hint || error ? `${id}-hint` : undefined, "aria-invalid": error ? true : undefined,
        className: `${plain ? "input" : ""} ${children.props.className ?? ""}`,
      })}
      {(hint || error) && <p id={`${id}-hint`} className={error ? "hint text-[var(--bad)]" : "hint"}>{error || hint}</p>}
    </div>
  );
}

export function Check({ label, hint, ...rest }: React.InputHTMLAttributes<HTMLInputElement> & { label: React.ReactNode; hint?: React.ReactNode }) {
  const id = useId();
  return (
    <div className="flex items-start gap-2.5">
      <input {...rest} id={id} type="checkbox" className="check" aria-describedby={hint ? `${id}-hint` : undefined} />
      <div>
        <label htmlFor={id} className="text-sm text-[var(--text-primary)]">{label}</label>
        {hint && <p id={`${id}-hint`} className="hint mt-0.5">{hint}</p>}
      </div>
    </div>
  );
}

export function Notice({ tone = "info", children, className = "" }: { tone?: Tone; children?: React.ReactNode; className?: string }) {
  if (!children) return null;
  return <div role={tone === "bad" ? "alert" : "status"} className={`notice notice-${tone} ${className}`}>{children}</div>;
}

/** The result of the last change, in the place where the change was made. */
export function Outcome({ of }: { of: { error: string | null; notice: string | null } }) {
  return of.error ? <Notice tone="bad" className="mt-3">{of.error}</Notice> : <Notice tone="good" className="mt-3">{of.notice}</Notice>;
}

export function Badge({ tone = "neutral", children }: { tone?: Tone; children: React.ReactNode }) {
  return <span className={`badge badge-${tone}`}>{children}</span>;
}

export function Stat({ label, value, note }: { label: string; value: React.ReactNode; note?: React.ReactNode }) {
  return (
    <div className="stat">
      <dt className="stat-label">{label}</dt>
      <dd className="stat-value">{value}</dd>
      {note && <dd className="hint mt-1">{note}</dd>}
    </div>
  );
}

export function Empty({ title, children, action }: { title: string; children?: React.ReactNode; action?: React.ReactNode }) {
  return (
    <div className="px-6 py-10 text-center">
      <p className="text-sm font-medium">{title}</p>
      {children && <p className="mx-auto mt-1.5 max-w-md text-sm text-[var(--text-secondary)]">{children}</p>}
      {action && <div className="mt-4 flex justify-center">{action}</div>}
    </div>
  );
}

export function Loading({ rows = 3, label = "Loading" }: { rows?: number; label?: string }) {
  return (
    <div role="status" aria-label={label} className="space-y-3">
      {Array.from({ length: rows }, (_, index) => <div key={index} className="h-16 animate-pulse rounded-lg bg-[var(--bg-surface)]" />)}
    </div>
  );
}

/** A page's main request: its first load, its failure with a retry, or its content. */
export function Ready<T>({ of, children, rows }: {
  of: { data: T | null; error: string | null; loading: boolean; reload: () => Promise<void> }; rows?: number; children: (data: T) => React.ReactNode;
}) {
  if (of.data) return <>{of.error && <Notice tone="warn" className="mb-4">This may be out of date. {of.error}</Notice>}{children(of.data)}</>;
  if (of.error) {
    return (
      <Notice tone="bad">
        <span>{of.error}</span>{" "}
        <button type="button" className="font-medium underline" onClick={() => void of.reload()}>Try again</button>
      </Notice>
    );
  }
  return <Loading rows={rows} />;
}

/** A wide table scrolls inside its own region, which the keyboard can reach too. */
export function TableScroll({ label, children }: { label: string; children: React.ReactNode }) {
  return <div role="region" aria-label={label} tabIndex={0} className="relative overflow-x-auto">{children}</div>;
}

/** Ask once more, in a native dialog that keeps the focus, before something that cannot be undone. */
export function Confirm({ trigger, title, children, confirm, onConfirm, variant = "danger", triggerVariant = "secondary", disabled, busy, label }: {
  trigger: React.ReactNode; title: string; children: React.ReactNode; confirm: string; onConfirm: () => void;
  variant?: Variant; triggerVariant?: Variant; disabled?: boolean; busy?: boolean; label?: string;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const id = useId();
  return (
    <>
      <Button variant={triggerVariant} disabled={disabled} busy={busy} aria-label={label} onClick={() => dialog.current?.showModal()}>{trigger}</Button>
      <dialog ref={dialog} aria-labelledby={id} className="dialog">
        <h2 id={id} className="text-base font-semibold">{title}</h2>
        <div className="mt-2 text-sm text-[var(--text-secondary)]">{children}</div>
        <div className="mt-5 flex justify-end gap-2">
          <Button autoFocus onClick={() => dialog.current?.close()}>Keep as it is</Button>
          <Button variant={variant} onClick={() => { dialog.current?.close(); onConfirm(); }}>{confirm}</Button>
        </div>
      </dialog>
    </>
  );
}

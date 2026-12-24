"use client";

import React, { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import {
  Activity,
  CreditCard,
  FolderKanban,
  LogOut,
  Moon,
  Search,
  Settings,
  ShieldAlert,
  Sun,
  Terminal,
} from "lucide-react";
import { apiFetch, AuthMe } from "@/lib/api";
import { useTheme } from "@/components/ThemeProvider";

export function BrandMark() {
  return (
    <span className="inline-flex items-center gap-2 font-semibold tracking-tight text-[var(--text-primary)]">
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" aria-hidden="true">
        <rect x="2" y="2" width="20" height="20" rx="4" stroke="var(--accent)" strokeWidth="1.75" />
        <circle cx="12" cy="12" r="5" stroke="var(--text-primary)" strokeWidth="1.5" />
        <circle cx="12" cy="12" r="1.75" fill="var(--accent)" />
        <line x1="12" y1="2" x2="12" y2="5" stroke="var(--border-strong)" strokeWidth="1.5" />
        <line x1="12" y1="19" x2="12" y2="22" stroke="var(--border-strong)" strokeWidth="1.5" />
        <line x1="2" y1="12" x2="5" y2="12" stroke="var(--border-strong)" strokeWidth="1.5" />
        <line x1="19" y1="12" x2="22" y2="12" stroke="var(--border-strong)" strokeWidth="1.5" />
      </svg>
      <span>CrowdLens</span>
    </span>
  );
}

export function AppShell({
  children,
  title,
  actions,
}: {
  children: React.ReactNode;
  title?: string;
  actions?: React.ReactNode;
}) {
  const pathname = usePathname();
  const router = useRouter();
  const { theme, toggleTheme } = useTheme();
  const [me, setMe] = useState<AuthMe | null>(null);
  const [loadingMe, setLoadingMe] = useState(true);
  const [cmdQuery, setCmdQuery] = useState("");
  const dialogRef = useRef<HTMLDialogElement | null>(null);

  useEffect(() => {
    apiFetch<AuthMe>("/api/auth/me")
      .then((data) => setMe(data))
      .catch(() => {
        setMe(null);
      })
      .finally(() => setLoadingMe(false));
  }, []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        if (dialogRef.current?.open) {
          dialogRef.current.close();
        } else {
          dialogRef.current?.showModal();
        }
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const navItems = [
    { href: "/dashboard", label: "Observatory", icon: FolderKanban },
    { href: "/settings/billing", label: "Billing & credits", icon: CreditCard },
    { href: "/settings", label: "Workspace settings", icon: Settings },
    ...(me?.user.role === "admin"
      ? [{ href: "/admin", label: "Admin console", icon: ShieldAlert }]
      : []),
  ];

  const commands = [
    { label: "Go to Observatory dashboard", href: "/dashboard" },
    { label: "Launch public Instant Audit", href: "/" },
    { label: "Manage Whop billing & credit balance", href: "/settings/billing" },
    { label: "Workspace retention & account settings", href: "/settings" },
    ...(me?.user.role === "admin"
      ? [{ label: "Open Founder Admin Console", href: "/admin" }]
      : []),
  ].filter((c) => c.label.toLowerCase().includes(cmdQuery.toLowerCase()));

  const handleLogout = async () => {
    await apiFetch("/api/auth/logout", { method: "POST" }).catch(() => {});
    router.push("/login");
  };

  return (
    <div className="flex min-h-screen bg-[var(--bg-canvas)] text-[var(--text-primary)]">
      {/* Persistent Observatory Sidebar */}
      <aside className="hidden w-60 shrink-0 flex-col border-r border-[var(--border-subtle)] bg-[var(--bg-surface)] md:flex">
        <div className="flex h-14 items-center justify-between border-b border-[var(--border-subtle)] px-4">
          <Link href="/dashboard" className="no-underline">
            <BrandMark />
          </Link>
        </div>

        <nav className="flex-1 space-y-1 p-3" aria-label="Workspace navigation">
          {navItems.map((item) => {
            const Icon = item.icon;
            const active = pathname === item.href || pathname.startsWith(`${item.href}/`);
            return (
              <Link
                key={item.href}
                href={item.href}
                className={`flex items-center gap-2.5 rounded px-3 py-2 text-sm transition-colors ${
                  active
                    ? "bg-[var(--bg-elevated)] font-medium text-[var(--text-primary)]"
                    : "text-[var(--text-secondary)] hover:bg-[var(--bg-elevated)] hover:text-[var(--text-primary)]"
                }`}
              >
                <Icon className="h-4 w-4 shrink-0" />
                <span>{item.label}</span>
              </Link>
            );
          })}
        </nav>

        <div className="border-t border-[var(--border-subtle)] p-3 text-xs">
          {loadingMe ? (
            <div className="h-12 animate-pulse rounded bg-[var(--bg-elevated)]" />
          ) : me ? (
            <div className="space-y-2">
              <div className="flex items-center justify-between">
                <span className="text-[var(--text-secondary)]">Credits</span>
                <span className="font-mono font-semibold text-[var(--text-primary)]">
                  {me.organization.spendable_credits ?? me.organization.credit_balance}
                </span>
              </div>
              <div className="flex items-center justify-between">
                <span className="truncate text-[var(--text-secondary)]">{me.user.email}</span>
              </div>
              <button
                type="button"
                onClick={handleLogout}
                className="flex w-full items-center gap-1.5 rounded border border-[var(--border-subtle)] px-2.5 py-1.5 text-left text-xs text-[var(--text-secondary)] hover:bg-[var(--bg-elevated)] hover:text-[var(--text-primary)]"
              >
                <LogOut className="h-3.5 w-3.5" />
                Sign out
              </button>
            </div>
          ) : (
            <Link
              href="/login"
              className="block rounded bg-[var(--accent)] px-3 py-2 text-center font-medium text-[var(--accent-foreground)]"
            >
              Sign in
            </Link>
          )}
        </div>
      </aside>

      {/* Main Content Area */}
      <div className="flex min-w-0 flex-1 flex-col">
        <header className="flex h-14 items-center justify-between gap-3 border-b border-[var(--border-subtle)] bg-[var(--bg-surface)] px-4 sm:px-6">
          <div className="flex min-w-0 items-center gap-3">
            <Link href="/dashboard" className="md:hidden">
              <BrandMark />
            </Link>
            {title && (
              <h1 className="truncate text-base font-semibold text-[var(--text-primary)]">
                {title}
              </h1>
            )}
          </div>

          <div className="flex items-center gap-2">
            {actions}
            <button
              type="button"
              onClick={() => dialogRef.current?.showModal()}
              className="hidden items-center gap-2 rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-2.5 py-1.5 text-xs text-[var(--text-secondary)] hover:border-[var(--border-strong)] sm:inline-flex"
              aria-label="Open command palette"
            >
              <Search className="h-3.5 w-3.5" />
              <span>Jump</span>
              <kbd className="rounded border border-[var(--border-subtle)] px-1 font-mono text-[10px]">
                Ctrl K
              </kbd>
            </button>
            <button
              type="button"
              onClick={toggleTheme}
              className="inline-flex h-8 w-8 items-center justify-center rounded border border-[var(--border-subtle)] text-[var(--text-secondary)] hover:bg-[var(--bg-elevated)] hover:text-[var(--text-primary)]"
              aria-label={`Switch to ${theme === "dark" ? "light" : "dark"} theme`}
            >
              {theme === "dark" ? <Sun className="h-4 w-4" /> : <Moon className="h-4 w-4" />}
            </button>
          </div>
        </header>

        <main className="mx-auto w-full max-w-7xl flex-1 p-4 sm:p-6">{children}</main>
      </div>

      {/* Native HTML5 <dialog> Command Palette (Modern Web Guidance) */}
      <dialog
        ref={dialogRef}
        onClick={(e) => {
          if (e.target === dialogRef.current) dialogRef.current.close();
        }}
        className="m-auto w-full max-w-lg rounded-md border border-[var(--border-strong)] bg-[var(--bg-surface)] p-0 text-[var(--text-primary)] shadow-2xl backdrop:bg-black/60"
      >
        <div className="flex items-center gap-2 border-b border-[var(--border-subtle)] px-3 py-2.5">
          <Terminal className="h-4 w-4 text-[var(--text-secondary)]" />
          <input
            type="text"
            value={cmdQuery}
            onChange={(e) => setCmdQuery(e.target.value)}
            placeholder="Navigate workspace..."
            className="w-full bg-transparent text-sm text-[var(--text-primary)] outline-none placeholder:text-[var(--text-muted)]"
            autoFocus
          />
          <button
            type="button"
            onClick={() => dialogRef.current?.close()}
            className="rounded border border-[var(--border-subtle)] px-1.5 py-0.5 font-mono text-[11px] text-[var(--text-secondary)]"
          >
            Esc
          </button>
        </div>
        <div className="max-h-72 overflow-y-auto p-2">
          {commands.map((cmd) => (
            <button
              key={cmd.href}
              type="button"
              onClick={() => {
                dialogRef.current?.close();
                router.push(cmd.href);
              }}
              className="flex w-full items-center justify-between rounded px-3 py-2 text-left text-sm text-[var(--text-primary)] hover:bg-[var(--bg-elevated)]"
            >
              <span>{cmd.label}</span>
              <Activity className="h-3.5 w-3.5 text-[var(--text-muted)]" />
            </button>
          ))}
          {commands.length === 0 && (
            <p className="px-3 py-4 text-xs text-[var(--text-muted)]">No matching routes.</p>
          )}
        </div>
      </dialog>
    </div>
  );
}

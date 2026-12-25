"use client";

import React, { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { CreditCard, FolderKanban, LogOut, Menu, Moon, Search, Settings, ShieldAlert, Sun, X } from "lucide-react";
import { ApiError, messageOf, post } from "@/lib/api";
import { forgetSession, useSession } from "@/lib/session";
import { plural } from "@/lib/format";
import { useTheme } from "@/components/ThemeProvider";
import { Button, ButtonLink, Empty, Loading, Notice, Panel } from "@/components/ui";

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

function active(pathname: string, href: string) {
  if (href === "/dashboard") return pathname === href || /^\/(projects|runs|onboarding)/.test(pathname);
  return pathname === href || (href !== "/settings" && pathname.startsWith(`${href}/`));
}

/** The frame of every signed-in page. A public page keeps the frame but asks nobody to sign in. */
export function AppShell({ children, title, actions, isPublic = false }: {
  children: React.ReactNode; title?: string; actions?: React.ReactNode; isPublic?: boolean;
}) {
  const pathname = usePathname();
  const router = useRouter();
  const { theme, toggleTheme } = useTheme();
  const { status, me, can } = useSession();
  const [query, setQuery] = useState("");
  const [accountError, setAccountError] = useState<string | null>(null);
  const palette = useRef<HTMLDialogElement>(null);
  const menu = useRef<HTMLDialogElement>(null);

  useEffect(() => { document.title = title ? `${title} · CrowdLens` : "CrowdLens"; }, [title]);
  useEffect(() => { menu.current?.close(); }, [pathname]);
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (!(event.metaKey || event.ctrlKey) || event.key.toLowerCase() !== "k") return;
      event.preventDefault();
      if (palette.current?.open) palette.current.close();
      else palette.current?.showModal();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const pages = [
    { href: "/dashboard", label: "Projects and runs", icon: FolderKanban },
    ...(can("billing.view") ? [{ href: "/settings/billing", label: "Billing and credits", icon: CreditCard }] : []),
    { href: "/settings", label: "Workspace settings", icon: Settings },
    ...(me?.user.role === "admin" ? [{ href: "/admin", label: "Operator console", icon: ShieldAlert }] : []),
  ];
  const matches = [...pages, ...(can("project.manage") ? [{ href: "/onboarding", label: "Add a project" }] : [])]
    .filter((page) => page.label.toLowerCase().includes(query.toLowerCase()));

  const signOut = async () => {
    setAccountError(null);
    try {
      await post("/api/auth/logout");
    } catch (error) {
      // An expired session is signed out already. Anything else may have left it open.
      if (!(error instanceof ApiError && error.status === 401)) {
        setAccountError(`You are still signed in. ${messageOf(error)}`);
        return;
      }
    }
    forgetSession();
    router.push("/login");
  };

  const openWorkspace = async (id: string) => {
    setAccountError(null);
    try {
      await post(`/api/team/open/${id}`);
      // A full load, so nothing of the other workspace stays on the screen.
      // eslint-disable-next-line @next/next/no-location-assign-relative-destination -- see above
      window.location.assign("/dashboard");
    } catch (error) {
      setAccountError(messageOf(error));
    }
  };

  const navigation = (
    <>
      {status !== "anonymous" && (
        <nav className="flex-1 space-y-1 p-3" aria-label="Workspace">
          {pages.map(({ href, label, icon: Icon }) => (
            <Link key={href} href={href} aria-current={active(pathname, href) ? "page" : undefined}
              className={`flex items-center gap-2.5 rounded-md px-3 py-2 text-sm ${active(pathname, href)
                ? "bg-[var(--bg-elevated)] font-medium text-[var(--text-primary)]"
                : "text-[var(--text-secondary)] hover:bg-[var(--bg-elevated)] hover:text-[var(--text-primary)]"}`}>
              <Icon className="h-4 w-4 shrink-0" aria-hidden />
              {label}
            </Link>
          ))}
        </nav>
      )}
      {status === "anonymous" && <div className="flex-1" />}
      <div className="border-t border-[var(--border-subtle)] p-3 text-sm">
        {me ? (
          <div className="space-y-2.5">
            {(me.workspaces?.length ?? 0) > 1 ? (
              <select aria-label="Workspace" value={me.organization.id} onChange={(event) => openWorkspace(event.target.value)} className="w-full">
                {me.workspaces!.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
              </select>
            ) : <p className="truncate font-medium">{me.organization.name}</p>}
            <p className="text-[var(--text-secondary)]">
              {me.organization.dispute_hold ? "Credits on hold" : plural(me.organization.spendable_credits ?? me.organization.credit_balance, "credit")}
            </p>
            <p className="truncate text-xs text-[var(--text-muted)]">{me.user.email}</p>
            <Button className="w-full" onClick={signOut}><LogOut className="h-3.5 w-3.5" aria-hidden />Sign out</Button>
            <Notice tone="bad">{accountError}</Notice>
          </div>
        ) : status === "anonymous" ? (
          <ButtonLink href={`/login?next=${encodeURIComponent(pathname)}`} variant="primary" className="w-full">Sign in</ButtonLink>
        ) : (
          <div className="h-16 animate-pulse rounded-md bg-[var(--bg-elevated)]" />
        )}
      </div>
    </>
  );

  return (
    <div className="flex min-h-screen bg-[var(--bg-canvas)] text-[var(--text-primary)]">
      <a href="#main" className="btn btn-primary sr-only focus:not-sr-only focus:absolute focus:left-3 focus:top-3 focus:z-50">Skip to content</a>
      <aside className="sticky top-0 hidden h-screen w-60 shrink-0 flex-col border-r border-[var(--border-subtle)] bg-[var(--bg-surface)] md:flex">
        <div className="flex h-14 items-center border-b border-[var(--border-subtle)] px-4">
          <Link href={me ? "/dashboard" : "/"}><BrandMark /></Link>
        </div>
        {navigation}
      </aside>

      <dialog ref={menu} aria-label="Menu" className="m-0 h-dvh max-h-none w-72 max-w-[85vw] border-r border-[var(--border-subtle)] bg-[var(--bg-surface)] p-0 text-[var(--text-primary)] backdrop:bg-black/60">
        <div className="flex h-full flex-col">
          <div className="flex h-14 items-center justify-between border-b border-[var(--border-subtle)] pl-4 pr-2">
            <BrandMark />
            <Button variant="quiet" aria-label="Close menu" onClick={() => menu.current?.close()}><X className="h-4 w-4" aria-hidden /></Button>
          </div>
          {navigation}
        </div>
      </dialog>

      <div className="flex min-w-0 flex-1 flex-col">
        <header className="flex min-h-14 flex-wrap items-center justify-between gap-x-3 gap-y-2 border-b border-[var(--border-subtle)] bg-[var(--bg-surface)] px-4 py-2 sm:px-6">
          <div className="flex min-w-0 items-center gap-2">
            <Button variant="quiet" className="md:hidden" aria-label="Open menu" onClick={() => menu.current?.showModal()}><Menu className="h-4 w-4" aria-hidden /></Button>
            {title && <h1 className="truncate text-base font-semibold">{title}</h1>}
          </div>
          <div className="flex items-center gap-2">
            {actions}
            <Button variant="quiet" className="hidden sm:inline-flex" onClick={() => palette.current?.showModal()}>
              <Search className="h-3.5 w-3.5" aria-hidden />Go to
              <kbd className="rounded border border-[var(--border-strong)] px-1 font-mono text-[10px]">Ctrl K</kbd>
            </Button>
            <Button variant="quiet" onClick={toggleTheme} aria-label={`Switch to ${theme === "dark" ? "light" : "dark"} theme`}>
              {theme === "dark" ? <Sun className="h-4 w-4" aria-hidden /> : <Moon className="h-4 w-4" aria-hidden />}
            </Button>
          </div>
        </header>
        <main id="main" className="mx-auto w-full max-w-7xl flex-1 p-4 sm:p-6">
          {isPublic || me ? children : status === "anonymous" ? (
            <Panel className="mx-auto max-w-lg">
              <Empty title="Sign in to see this page" action={
                <ButtonLink variant="primary" href={`/login?next=${encodeURIComponent(pathname)}`}>Sign in</ButtonLink>}>
                Your session has ended, or you have not signed in on this device.
              </Empty>
            </Panel>
          ) : status === "error" ? (
            <Notice tone="bad">Your workspace could not be loaded. Refresh the page to try again.</Notice>
          ) : <Loading />}
        </main>
      </div>

      <dialog ref={palette} aria-label="Go to a page" className="dialog p-0"
        onClick={(event) => { if (event.target === palette.current) palette.current?.close(); }}>
        <input type="search" value={query} onChange={(event) => setQuery(event.target.value)} aria-label="Search pages" placeholder="Search pages"
          className="w-full border-b border-[var(--border-subtle)] bg-transparent px-4 py-3 text-sm outline-none" />
        <ul className="max-h-72 overflow-y-auto p-2">
          {matches.map(({ href, label }) => (
            <li key={href}>
              <Link href={href} onClick={() => palette.current?.close()} className="block rounded-md px-3 py-2 text-sm hover:bg-[var(--bg-elevated)]">{label}</Link>
            </li>
          ))}
          {!matches.length && <li className="px-3 py-4 text-sm text-[var(--text-muted)]">No page has that name.</li>}
        </ul>
      </dialog>
    </div>
  );
}

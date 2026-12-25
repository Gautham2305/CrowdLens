import React from "react";
import Link from "next/link";
import { BrandMark } from "@/components/BrandMark";
import { ThemeButton } from "@/components/ThemeProvider";

const LEGAL = { terms: "Terms", privacy: "Privacy", refunds: "Refunds", aup: "Acceptable use" };

/** The frame of a page that anyone can open. */
export function PublicFrame({ children, nav, sign = false }: { children: React.ReactNode; nav?: React.ReactNode; sign?: boolean }) {
  return (
    <div className="flex min-h-screen flex-col bg-[var(--bg-canvas)] text-[var(--text-primary)]">
      <header className={sign ? "sign" : ""}>
        <div className="mx-auto flex min-h-16 max-w-6xl flex-wrap items-center justify-between gap-x-6 px-4 sm:px-6">
          <Link href="/"><BrandMark /></Link>
          <div className="flex items-center gap-1">{nav}<ThemeButton /></div>
        </div>
      </header>
      {children}
      <footer className="mt-auto border-t border-[var(--border-subtle)]">
        <nav aria-label="More pages" className="mx-auto flex max-w-6xl flex-wrap gap-x-6 gap-y-2 px-4 py-8 text-sm sm:px-6">
          <Link href="/help" className="text-[var(--text-secondary)] hover:underline">Help</Link>
          {Object.entries(LEGAL).map(([key, name]) => <Link key={key} href={`/legal/${key}`} className="text-[var(--text-secondary)] hover:underline">{name}</Link>)}
        </nav>
      </footer>
    </div>
  );
}

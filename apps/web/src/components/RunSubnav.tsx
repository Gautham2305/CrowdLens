"use client";

import React from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { BarChart3, FileText, Gauge, Radio, Zap } from "lucide-react";

export function RunSubnav({ runId }: { runId: string }) {
  const pathname = usePathname();
  const tabs = [
    { href: `/runs/${runId}/live`, label: "Live Observatory", icon: Radio },
    { href: `/runs/${runId}/journeys`, label: "Journeys & friction", icon: BarChart3 },
    { href: `/runs/${runId}/performance`, label: "Performance & CrUX", icon: Gauge },
    { href: `/runs/${runId}/load`, label: "Authorized load", icon: Zap },
    { href: `/runs/${runId}/report`, label: "Report & exports", icon: FileText },
  ];

  return (
    <nav
      aria-label="Run views"
      className="mb-5 flex flex-wrap items-center gap-1 border-b border-[var(--border-subtle)] pb-2"
    >
      {tabs.map((tab) => {
        const Icon = tab.icon;
        const active = pathname === tab.href;
        return (
          <Link
            key={tab.href}
            href={tab.href}
            className={`inline-flex items-center gap-1.5 rounded px-3 py-1.5 text-xs font-medium transition-colors ${
              active
                ? "bg-[var(--bg-elevated)] text-[var(--text-primary)] ring-1 ring-[var(--border-strong)]"
                : "text-[var(--text-secondary)] hover:bg-[var(--bg-surface)] hover:text-[var(--text-primary)]"
            }`}
          >
            <Icon className="h-3.5 w-3.5" />
            {tab.label}
          </Link>
        );
      })}
    </nav>
  );
}

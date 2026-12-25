import type { Metadata } from "next";
import { IBM_Plex_Mono, Plus_Jakarta_Sans } from "next/font/google";
import { connection } from "next/server";
import "./globals.css";
import { ThemeProvider } from "@/components/ThemeProvider";

const jakarta = Plus_Jakarta_Sans({
  subsets: ["latin"],
  variable: "--font-sans",
  display: "swap",
});

const plexMono = IBM_Plex_Mono({
  subsets: ["latin"],
  weight: ["400", "500", "600"],
  variable: "--font-mono",
  display: "swap",
});

export const metadata: Metadata = {
  title: "CrowdLens — Autonomous Application Intelligence & Virtual User Observatory",
  description:
    "Deploy up to 20 mechanically enforced virtual user personas and nine deterministic quality engines against real browser-rendered applications.",
};

export default async function RootLayout({ children }: { children: React.ReactNode }) {
  // A page built ahead of time has no nonce, and its scripts would be refused. Each page is rendered on request.
  await connection();
  return (
    <html lang="en" className={`${jakarta.variable} ${plexMono.variable}`} data-theme="dark" suppressHydrationWarning>
      <body>
        <ThemeProvider>{children}</ThemeProvider>
      </body>
    </html>
  );
}

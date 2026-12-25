import type { Metadata } from "next";
import { Atkinson_Hyperlegible_Mono, Atkinson_Hyperlegible_Next } from "next/font/google";
import { connection } from "next/server";
import "./globals.css";
import { ThemeProvider } from "@/components/ThemeProvider";

// Drawn by the Braille Institute for readers with low vision. A tool that tests for such readers should serve them too.
const atkinson = Atkinson_Hyperlegible_Next({ subsets: ["latin"], variable: "--font-atkinson", display: "swap" });
const atkinsonMono = Atkinson_Hyperlegible_Mono({ subsets: ["latin"], variable: "--font-atkinson-mono", display: "swap" });

export const metadata: Metadata = {
  title: "CrowdLens: see where visitors stop, and why",
  description: "Send up to 20 simulated visitors through a web application that you own. See where each one stops, with defects that were checked twice and tests that prove the fix.",
};

export default async function RootLayout({ children }: { children: React.ReactNode }) {
  // A page built ahead of time has no nonce, and its scripts would be refused. Each page is rendered on request.
  await connection();
  return (
    <html lang="en" className={`${atkinson.variable} ${atkinsonMono.variable}`} data-theme="dark" suppressHydrationWarning>
      <body>
        <ThemeProvider>{children}</ThemeProvider>
      </body>
    </html>
  );
}

"use client";

import { Moon, Sun } from "lucide-react";
import React, { createContext, useCallback, useContext, useEffect, useSyncExternalStore } from "react";

type Theme = "dark" | "light";

interface ThemeContextValue {
  theme: Theme;
  toggleTheme: () => void;
}

const ThemeContext = createContext<ThemeContextValue>({
  theme: "dark",
  toggleTheme: () => {},
});

let currentTheme: Theme | null = null;
const listeners = new Set<() => void>();

function readClientTheme(): Theme {
  if (currentTheme) return currentTheme;
  if (typeof window === "undefined") return "dark";
  const saved = window.localStorage.getItem("crowdlens-theme") as Theme | null;
  if (saved === "light" || saved === "dark") {
    currentTheme = saved;
    return saved;
  }
  currentTheme = window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
  return currentTheme;
}

function subscribe(cb: () => void) {
  listeners.add(cb);
  return () => listeners.delete(cb);
}

export function ThemeProvider({ children }: { children: React.ReactNode }) {
  const theme = useSyncExternalStore<Theme>(subscribe, readClientTheme, () => "dark");

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
  }, [theme]);

  const toggleTheme = useCallback(() => {
    const next: Theme = readClientTheme() === "dark" ? "light" : "dark";
    currentTheme = next;
    document.documentElement.dataset.theme = next;
    window.localStorage.setItem("crowdlens-theme", next);
    listeners.forEach((l) => l());
  }, []);

  return <ThemeContext.Provider value={{ theme, toggleTheme }}>{children}</ThemeContext.Provider>;
}

export function ThemeButton() {
  const { theme, toggleTheme } = useContext(ThemeContext);
  return (
    <button type="button" className="btn btn-quiet" onClick={toggleTheme} aria-label={`Switch to ${theme === "dark" ? "light" : "dark"} theme`}>
      {theme === "dark" ? <Sun className="h-4 w-4" aria-hidden /> : <Moon className="h-4 w-4" aria-hidden />}
    </button>
  );
}

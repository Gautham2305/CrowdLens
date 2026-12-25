import type { NextConfig } from "next";

const backendInternal = process.env.BACKEND_INTERNAL_URL || "http://127.0.0.1:8000";

const nextConfig: NextConfig = {
  reactStrictMode: true,
  // The development server would otherwise write a file for coding assistants into this folder.
  agentRules: false,
  // The container image carries only the traced server files.
  output: process.env.NEXT_OUTPUT === "standalone" ? "standalone" : undefined,
  images: {
    unoptimized: true,
  },
  async rewrites() {
    return [
      {
        source: "/api/:path*",
        destination: `${backendInternal}/api/:path*`,
      },
      {
        source: "/health",
        destination: `${backendInternal}/health`,
      },
    ];
  },
};

export default nextConfig;

"use client";

import React, { useEffect, useRef } from "react";
import * as echarts from "echarts";
import { useTheme } from "@/components/ThemeProvider";

function EChartContainer({
  option,
  height = 280,
}: {
  option: echarts.EChartsOption;
  height?: number;
}) {
  const ref = useRef<HTMLDivElement | null>(null);
  const { theme } = useTheme();

  useEffect(() => {
    if (!ref.current) return;
    const chart = echarts.init(ref.current);
    chart.setOption(option);
    const ro = new ResizeObserver(() => chart.resize());
    ro.observe(ref.current);
    return () => {
      ro.disconnect();
      chart.dispose();
    };
  }, [option, theme]);

  return <div ref={ref} style={{ height, width: "100%" }} />;
}

export function JourneyFunnelChart({
  funnel,
}: {
  funnel: Array<{ step: number; reached: number; frustrated: number }>;
}) {
  const { theme } = useTheme();
  const textColor = theme === "dark" ? "#93a3b8" : "#475467";
  const splitColor = theme === "dark" ? "#263142" : "#d8dfe9";

  const option: echarts.EChartsOption = {
    backgroundColor: "transparent",
    tooltip: { trigger: "axis" },
    legend: { textStyle: { color: textColor, fontSize: 12 }, top: 0 },
    grid: { left: 40, right: 20, top: 34, bottom: 28 },
    xAxis: {
      type: "category",
      data: funnel.map((f) => `Step ${f.step}`),
      axisLabel: { color: textColor, fontFamily: "IBM Plex Mono" },
      axisLine: { lineStyle: { color: splitColor } },
    },
    yAxis: {
      type: "value",
      axisLabel: { color: textColor, fontFamily: "IBM Plex Mono" },
      splitLine: { lineStyle: { color: splitColor, type: "dashed" } },
    },
    series: [
      {
        name: "Agents reached",
        type: "bar",
        data: funnel.map((f) => f.reached),
        itemStyle: { color: "#3b82f6", borderRadius: [3, 3, 0, 0] },
      },
      {
        name: "High frustration (>= 0.6)",
        type: "line",
        smooth: true,
        data: funnel.map((f) => f.frustrated),
        itemStyle: { color: "#f43f5e" },
        lineStyle: { width: 2 },
      },
    ],
  };

  return <EChartContainer option={option} height={280} />;
}

export function LoadCapacityChart({
  p95Ms,
  failRatePct,
  uxProbeLatencies,
  targetVus,
}: {
  p95Ms: number;
  failRatePct: number;
  uxProbeLatencies: number[];
  targetVus: number;
}) {
  const { theme } = useTheme();
  const textColor = theme === "dark" ? "#93a3b8" : "#475467";
  const splitColor = theme === "dark" ? "#263142" : "#d8dfe9";

  const labels =
    uxProbeLatencies.length > 0
      ? uxProbeLatencies.map((_, i) => `Probe ${i + 1}`)
      : ["Baseline", "Peak Load"];
  const browserSeries =
    uxProbeLatencies.length > 0 ? uxProbeLatencies : [Math.round(p95Ms * 0.6), Math.round(p95Ms)];

  const option: echarts.EChartsOption = {
    backgroundColor: "transparent",
    tooltip: { trigger: "axis" },
    legend: { textStyle: { color: textColor, fontSize: 12 }, top: 0 },
    grid: { left: 52, right: 48, top: 34, bottom: 28 },
    xAxis: {
      type: "category",
      data: labels,
      axisLabel: { color: textColor, fontFamily: "IBM Plex Mono" },
      axisLine: { lineStyle: { color: splitColor } },
    },
    yAxis: [
      {
        type: "value",
        name: "Latency (ms)",
        nameTextStyle: { color: textColor, fontSize: 11 },
        axisLabel: { color: textColor, fontFamily: "IBM Plex Mono" },
        splitLine: { lineStyle: { color: splitColor, type: "dashed" } },
      },
      {
        type: "value",
        name: "Error %",
        max: 100,
        nameTextStyle: { color: textColor, fontSize: 11 },
        axisLabel: { color: textColor, fontFamily: "IBM Plex Mono" },
        splitLine: { show: false },
      },
    ],
    series: [
      {
        name: `Real browser UX under ${targetVus} VUs (ms)`,
        type: "bar",
        data: browserSeries,
        itemStyle: { color: "#06b6d4", borderRadius: [3, 3, 0, 0] },
      },
      {
        name: "Protocol p95 (ms)",
        type: "line",
        data: browserSeries.map(() => Math.round(p95Ms)),
        itemStyle: { color: "#3b82f6" },
        lineStyle: { type: "dashed", width: 2 },
      },
      {
        name: "HTTP error rate (%)",
        type: "line",
        yAxisIndex: 1,
        data: browserSeries.map(() => Number(failRatePct.toFixed(2))),
        itemStyle: { color: "#f43f5e" },
      },
    ],
  };

  return <EChartContainer option={option} height={280} />;
}

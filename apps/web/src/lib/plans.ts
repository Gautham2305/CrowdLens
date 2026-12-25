export interface Plan { name: string; price_usd: number; credits: number; billing_period?: string; max_agents?: number; allow_schedules?: boolean }

export const period = (plan: Plan) => plan.billing_period === "one_time" ? "once" : `per ${(plan.billing_period ?? "month").replace(/ly$/, "")}`;

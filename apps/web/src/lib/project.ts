export interface ReadScope { prefixes: string[]; exclusions: string[]; asset_hosts: string[]; graphql_paths: string[] }

export interface EnvironmentInfo {
  id: string;
  name: string;
  base_url: string;
  origin_host: string;
  mode: string;
  is_verified: boolean;
  is_sandbox_attested: boolean;
  observe_read_paths?: string[];
  observe_scope?: ReadScope;
}

export interface ProjectDetail {
  id: string;
  name: string;
  primary_url: string;
  description?: string | null;
  environments: EnvironmentInfo[];
}

export interface Challenge { verification_id: string; method: "dns_txt" | "well_known"; token: string; place: string; last_error?: string | null }

export interface Authority {
  verified_until: string | null;
  pending: Challenge | null;
  load_authorizations: Array<{ id: string; owner_name: string; max_vus: number; max_duration_seconds: number; window_end: string }>;
}

// T3 Code backend status and runtime settings (fork feature). Kept out of
// settings.ts so syncing with upstream Mira does not touch this API.

import { fetchJson, putJson } from "./http"

export interface T3CodeModelOption {
  id: string
  values: (string | boolean)[]
  default?: string | boolean | null
}

export interface T3CodeDiscoveredModel {
  id: string
  spec: string
  label: string
  model_label: string
  options: T3CodeModelOption[]
}

export interface T3CodeDiscoveredProvider {
  id: string
  driver: string
  display_name: string
  available: boolean
  constraints: string[]
  runtime_modes: string[]
  omitted_models: number
  models: T3CodeDiscoveredModel[]
}

export interface T3CodeSessionRecord {
  thread_id: string
  run_id?: string | null
  link?: string | null
  provider_instance_id: string
  model: string
  executed_model?: string | null
  purpose: string
  status: string
  duration_ms: number
  error?: string | null
}

export interface T3CodeStatusResponse {
  enabled: boolean
  connected: boolean
  endpoint: string
  environment_id?: string | null
  runtime_mode: string
  interaction_mode: string
  runtime_mode_ceiling?: string | null
  interaction_mode_ceiling?: string | null
  workspace_mode: string
  active_threads: number
  max_concurrent_threads: number
  error?: string | null
  providers: T3CodeDiscoveredProvider[]
  routing: Record<string, string>
  config_routing?: Record<string, string>
  fallback: {
    enabled: boolean
    targets: string[]
    on_usage_limit: boolean
    on_error: boolean
  }
  // Pinned model spec -> newer spec of the same model line that T3 Code offers.
  model_updates?: Record<string, string>
  profile: string
  profiles: Record<string, { description: string; security_only: boolean }>
  recent_reviews: {
    repo: string
    pr_number: number
    pr_title: string
    pr_url: string
    status: string
    t3_sessions: T3CodeSessionRecord[]
  }[]
}

export interface T3CodeSettingsUpdate {
  routing?: Record<string, string>
  fallback_enabled?: boolean
  fallback_targets?: string[]
  fallback_on_usage_limit?: boolean
  fallback_on_error?: boolean
  max_concurrent_threads?: number
  profile?: string
}

export const t3codeApi = {
  getT3CodeStatus: (refresh: boolean = false, search?: string) => {
    const params = new URLSearchParams()
    if (refresh) params.set("refresh", "true")
    if (search && search.trim()) params.set("search", search.trim())
    const qs = params.toString()
    return fetchJson<T3CodeStatusResponse>(
      `/api/settings/t3code/status${qs ? `?${qs}` : ""}`
    )
  },

  saveT3CodeSettings: (body: T3CodeSettingsUpdate) =>
    putJson<{ ok: boolean }>("/api/settings/t3code", body),
}

import { ExternalLink, Loader2, RefreshCw } from "lucide-react"
import { useCallback, useEffect, useMemo, useState } from "react"

import { ModelCombobox, type ModelOption } from "@/components/model-combobox"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import {
  t3codeApi,
  type T3CodeSettingsUpdate,
  type T3CodeStatusResponse,
} from "@/lib/api/t3code"

const ROUTING_STAGE_LABELS: { key: string; label: string; hint: string }[] = [
  {
    key: "indexing",
    label: "Indexing & Summarization",
    hint: "Fast/low-cost provider for file and directory summaries.",
  },
  {
    key: "review",
    label: "Primary Code Review",
    hint: "Main reviewing agent for bugs, regressions, and logic errors.",
  },
  {
    key: "security",
    label: "Security Analysis",
    hint: "Dedicated security sweep for injection, auth, and exposure risks.",
  },
  {
    key: "verification",
    label: "Cross-Model Verification",
    hint: "Independent critique pass that filters false positives.",
  },
  {
    key: "summary",
    label: "PR Walkthrough & Summary",
    hint: "Generates PR walkthroughs, diagrams, and release summaries.",
  },
  {
    key: "chat",
    label: "Conversational Q&A",
    hint: "Handles @mira questions and explain commands on PRs.",
  },
]

function extractHref(link?: string | null): string | null {
  if (!link) return null
  const mdMatch = /^\[[^\]]*\]\(([^)]+)\)$/.exec(link.trim())
  const raw = mdMatch ? mdMatch[1] : link.trim()
  if (
    raw.startsWith("https://") ||
    raw.startsWith("http://") ||
    raw.startsWith("t3-thread://")
  ) {
    return raw
  }
  return null
}

export function T3CodeSettingsCard() {
  const [status, setStatus] = useState<T3CodeStatusResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [refreshing, setRefreshing] = useState(false)
  const [searchQuery, setSearchQuery] = useState("")
  const [routing, setRouting] = useState<Record<string, string>>({})
  const [profile, setProfile] = useState("")
  const [fallbackEnabled, setFallbackEnabled] = useState(false)
  const [fallbackTargetsText, setFallbackTargetsText] = useState("")
  const [maxConcurrent, setMaxConcurrent] = useState("3")
  const [saving, setSaving] = useState(false)
  const [saved, setSaved] = useState(false)
  const [error, setError] = useState("")
  // Fields the admin edited; only these are saved so YAML values are not frozen as overrides.
  const [dirty, setDirty] = useState<Set<string>>(new Set())
  const markDirty = (field: string) =>
    setDirty((prev) => new Set(prev).add(field))

  const loadStatus = useCallback(
    async (refresh = false, search?: string, syncForm = true) => {
      if (refresh) setRefreshing(true)
      else setLoading(true)
      setError("")
      try {
        const data = await t3codeApi.getT3CodeStatus(refresh, search)
        setStatus(data)
        if (syncForm) {
          setRouting(data.routing ?? {})
          setProfile(data.profile ?? "")
          setFallbackEnabled(Boolean(data.fallback?.enabled))
          setFallbackTargetsText((data.fallback?.targets ?? []).join(", "))
          setMaxConcurrent(String(data.max_concurrent_threads ?? 3))
          setDirty(new Set())
        }
      } catch (err) {
        setError(
          err instanceof Error ? err.message : "Could not load T3 Code status."
        )
      } finally {
        setLoading(false)
        setRefreshing(false)
      }
    },
    []
  )

  useEffect(() => {
    void loadStatus(false)
  }, [loadStatus])

  const discoveredOptions: ModelOption[] = useMemo(() => {
    if (!status) return []
    const opts: ModelOption[] = []
    for (const prov of status.providers) {
      if (!prov.available) continue
      for (const m of prov.models) {
        opts.push({ value: m.spec, label: m.label, recommended: false })
      }
    }
    opts.sort((a, b) => a.label.localeCompare(b.label))
    return opts
  }, [status])

  const handleSave = async () => {
    const parsedConc = Number(maxConcurrent)
    if (!Number.isInteger(parsedConc) || parsedConc < 1 || parsedConc > 20) {
      setError("Max concurrent threads must be an integer between 1 and 20.")
      return
    }
    setSaving(true)
    setSaved(false)
    setError("")
    try {
      const body: T3CodeSettingsUpdate = {}
      if (dirty.has("routing")) body.routing = routing
      if (dirty.has("profile")) body.profile = profile
      if (dirty.has("fallback_enabled")) body.fallback_enabled = fallbackEnabled
      if (dirty.has("fallback_targets")) {
        body.fallback_targets = fallbackTargetsText
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean)
      }
      if (dirty.has("max_concurrent_threads"))
        body.max_concurrent_threads = parsedConc
      await t3codeApi.saveT3CodeSettings(body)
      setSaved(true)
      setTimeout(() => setSaved(false), 2000)
      await loadStatus(false)
    } catch (err) {
      setError(
        err instanceof Error ? err.message : "Failed to save T3 Code settings."
      )
    } finally {
      setSaving(false)
    }
  }

  return (
    <Card>
      <CardHeader className="flex flex-row items-start justify-between gap-4">
        <div>
          <CardTitle className="flex items-center gap-2">
            T3 Code Integration
            {status && (
              <span
                className={`inline-flex items-center rounded-full px-2 py-0.5 text-xs font-medium ${
                  status.connected
                    ? "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300"
                    : "bg-destructive/15 text-destructive"
                }`}
              >
                {status.connected ? "Connected" : "Disconnected"}
              </span>
            )}
          </CardTitle>
          <CardDescription>
            Dynamic provider discovery, per-stage model routing, review
            profiles, and opt-in fallback via your existing T3 Code
            installation.
          </CardDescription>
        </div>
        <Button
          size="sm"
          variant="outline"
          disabled={refreshing || loading}
          onClick={() => void loadStatus(true, searchQuery, !status)}
        >
          {refreshing ? (
            <Loader2 className="mr-2 h-3.5 w-3.5 animate-spin" />
          ) : (
            <RefreshCw className="mr-2 h-3.5 w-3.5" />
          )}
          Refresh discovery
        </Button>
      </CardHeader>

      <CardContent className="space-y-6">
        {loading && (
          <p className="text-sm text-muted-foreground">
            Connecting to T3 Code…
          </p>
        )}

        {error && !status && (
          <p role="alert" className="text-xs text-destructive">
            {error}
          </p>
        )}

        {status && (
          <>
            <div className="grid gap-2 rounded-md border p-3 text-xs text-muted-foreground sm:grid-cols-3">
              <div>
                <span className="font-medium text-foreground">Endpoint:</span>{" "}
                <code>{status.endpoint}</code>
              </div>
              <div>
                <span className="font-medium text-foreground">Isolation:</span>{" "}
                <code>
                  {status.workspace_mode} / {status.runtime_mode}/
                  {status.interaction_mode}
                </code>
              </div>
              <div>
                <span className="font-medium text-foreground">
                  Active threads:
                </span>{" "}
                {status.active_threads} / {status.max_concurrent_threads}
              </div>
            </div>

            {status.error && (
              <p
                role="alert"
                className="rounded-md border border-destructive/40 bg-destructive/10 p-3 text-xs text-destructive"
              >
                {status.error}
              </p>
            )}

            {Object.keys(status.model_updates ?? {}).length > 0 && (
              <div
                role="status"
                className="rounded-md border border-amber-500/40 bg-amber-500/10 p-3 text-xs text-amber-700 dark:text-amber-400"
              >
                <p className="font-medium">Newer models available</p>
                <ul className="mt-1 space-y-0.5 font-mono">
                  {Object.entries(status.model_updates ?? {}).map(([pinned, newer]) => (
                    <li key={pinned}>
                      {pinned} → {newer}
                    </li>
                  ))}
                </ul>
              </div>
            )}

            <div className="space-y-2">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <label className="text-sm font-medium">
                  Discovered T3 Providers (
                  {status.providers.filter((p) => p.available).length} active)
                </label>
                <div className="flex items-center gap-2">
                  <Input
                    className="h-8 w-52 text-xs"
                    placeholder="Search catalog (e.g. opencode)…"
                    value={searchQuery}
                    onChange={(e) => setSearchQuery(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" && !refreshing && !loading) {
                        void loadStatus(true, searchQuery, false)
                      }
                    }}
                  />
                  <Button
                    size="sm"
                    variant="secondary"
                    className="h-8 text-xs"
                    disabled={refreshing || loading}
                    onClick={() => void loadStatus(true, searchQuery, false)}
                  >
                    Search
                  </Button>
                </div>
              </div>
              <div className="flex flex-wrap gap-2">
                {status.providers.map((p) => (
                  <span
                    key={p.id}
                    className={`rounded-md border px-2.5 py-1 text-xs ${
                      p.available
                        ? "border-border bg-muted/40 text-foreground"
                        : "border-border/50 text-muted-foreground opacity-60"
                    }`}
                  >
                    <strong>{p.display_name}</strong> ({p.id}) ·{" "}
                    {p.models.length}
                    {p.omitted_models > 0 ? `+${p.omitted_models}` : ""} models
                  </span>
                ))}
              </div>
            </div>

            <div className="space-y-2">
              <label className="text-sm font-medium">Review Profile</label>
              <Select
                value={profile || "__default__"}
                onValueChange={(v) => {
                  setProfile(v === "__default__" ? "" : v)
                  markDirty("profile")
                }}
              >
                <SelectTrigger>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="__default__">
                    Default (use mira.yaml settings)
                  </SelectItem>
                  {Object.entries(status.profiles).map(([name, info]) => (
                    <SelectItem key={name} value={name}>
                      {name.charAt(0).toUpperCase() + name.slice(1)} —{" "}
                      {info.description}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>

            <div className="space-y-3">
              <div>
                <h3 className="text-sm font-medium">Per-Stage Model Routing</h3>
                <p className="text-xs text-muted-foreground">
                  Assign any discovered T3 provider and model (format{" "}
                  <code>provider::model</code>) to individual review stages.
                  Leave blank to inherit the default tier model.
                </p>
              </div>
              <div className="grid gap-4 sm:grid-cols-2">
                {ROUTING_STAGE_LABELS.map(({ key, label, hint }) => (
                  <div key={key} className="space-y-1.5">
                    <label className="text-xs font-medium">{label}</label>
                    <ModelCombobox
                      value={routing[key] ?? ""}
                      onChange={(val) => {
                        setRouting((prev) => ({ ...prev, [key]: val }))
                        markDirty("routing")
                      }}
                      options={discoveredOptions}
                      configModel={status.config_routing?.[key] ?? ""}
                    />
                    <p className="text-[11px] text-muted-foreground">{hint}</p>
                  </div>
                ))}
              </div>
            </div>

            <div className="grid gap-4 border-t pt-4 sm:grid-cols-2">
              <div className="space-y-2">
                <label className="flex items-center gap-2 text-sm font-medium">
                  <input
                    type="checkbox"
                    checked={fallbackEnabled}
                    onChange={(e) => {
                      setFallbackEnabled(e.target.checked)
                      markDirty("fallback_enabled")
                    }}
                    className="h-4 w-4 rounded border"
                  />
                  Enable opt-in provider fallback
                </label>
                <Input
                  value={fallbackTargetsText}
                  onChange={(e) => {
                    setFallbackTargetsText(e.target.value)
                    markDirty("fallback_targets")
                  }}
                  placeholder="codex, claudeAgent, opencode::opencode/deepseek-v4.1-flash-free"
                  disabled={!fallbackEnabled}
                />
                <p className="text-xs text-muted-foreground">
                  Off by default so Mira never unexpectedly consumes another
                  provider's subscription quota on failure or usage limits.
                </p>
              </div>
              <div className="space-y-2">
                <label className="text-sm font-medium">
                  Max Concurrent T3 Threads
                </label>
                <Input
                  type="number"
                  min={1}
                  max={20}
                  value={maxConcurrent}
                  onChange={(e) => {
                    setMaxConcurrent(e.target.value)
                    markDirty("max_concurrent_threads")
                  }}
                />
                <p className="text-xs text-muted-foreground">
                  Caps parallel T3 agent sessions across simultaneous chunks and
                  pull request reviews (1–20).
                </p>
              </div>
            </div>

            {error && (
              <p role="alert" className="text-xs text-destructive">
                {error}
              </p>
            )}

            <div className="flex items-center gap-3">
              <Button
                size="sm"
                onClick={() => void handleSave()}
                disabled={saving}
              >
                {saving && <Loader2 className="mr-2 h-3 w-3 animate-spin" />}
                Save T3 Code Settings
              </Button>
              {saved && (
                <span className="text-xs text-muted-foreground">Saved</span>
              )}
            </div>

            {status.recent_reviews.length > 0 && (
              <div className="space-y-2 border-t pt-4">
                <h3 className="text-sm font-medium">Recent T3 Code Sessions</h3>
                <div className="space-y-2">
                  {status.recent_reviews.map((rev) => (
                    <div
                      key={`${rev.repo}#${rev.pr_number}`}
                      className="rounded-md border p-2.5 text-xs"
                    >
                      <div className="font-medium">
                        {rev.repo}#{rev.pr_number} ({rev.status})
                      </div>
                      <div className="mt-1 flex flex-wrap gap-2">
                        {rev.t3_sessions.map((s) => {
                          const href = extractHref(s.link)
                          return (
                            <span
                              key={`${s.thread_id}:${s.run_id ?? ""}`}
                              className="inline-flex items-center gap-1 rounded bg-muted px-2 py-0.5"
                            >
                              <span>
                                {s.purpose}: {s.provider_instance_id}::{s.model}{" "}
                                ({Math.round(s.duration_ms / 1000)}s)
                              </span>
                              {href && (
                                <a
                                  href={href}
                                  target="_blank"
                                  rel="noreferrer"
                                  className="text-primary underline-offset-2 hover:underline"
                                  title="Open thread in T3 Code"
                                >
                                  <ExternalLink className="h-3 w-3" />
                                </a>
                              )}
                            </span>
                          )
                        })}
                      </div>
                    </div>
                  ))}
                </div>
              </div>
            )}
          </>
        )}
      </CardContent>
    </Card>
  )
}

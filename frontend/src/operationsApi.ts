import { isTauri } from "@tauri-apps/api/core";
import { apiFetch, desktopConnected, desktopLocal } from "./desktop/transport";
import type { WorkTarget } from "./types";

// 普通网页只在回环地址尝试访问。请求头用于同源检查，最终授权始终由服务端判定。
export function localOperations(location: Pick<Location, "protocol" | "hostname"> = window.location) {
  // 桌面页面即使位于回环地址，也只能按已绑定的连接判断，未绑定时保持拒绝。
  if (desktopConnected() || isTauri()) return desktopLocal();
  return (location.protocol === "http:" || location.protocol === "https:")
    && ["localhost", "127.0.0.1", "[::1]"].includes(location.hostname);
}

export function operationsRequest(): RequestInit {
  if (desktopConnected()) return { cache: "no-store" };
  return localOperations() ? {
    headers: { "X-DotClaw-Operations": "1" },
    mode: "same-origin", redirect: "error", cache: "no-store",
  } : {};
}

export type OperationsPage =
  | { kind: "health" | "backup" }
  | { kind: "incident"; id: number }
  | { kind: "runs"; runId?: string }
  | { kind: "usage"; day?: string; runId?: string; rootRunId?: string };

export type OperationsTarget = "sources" | WorkTarget | { kind: "session" | "execution" | "task" | "run"; id: string };
export type OpenTarget = (target: OperationsTarget) => void;

export interface VerifiedBackup {
  checked_at: string;
  schema: number;
  program: string;
  usage: boolean;
}

export interface BackupStatus {
  categories: string[];
  omissions: string[];
  last_verified_backup: VerifiedBackup | null;
  partial: boolean;
}

interface Evidence {
  component: string;
  reason_code: string;
  impact: string;
  target?: OperationsTarget | null;
}

export interface HealthCheck extends Evidence {
  state: "ok" | "abnormal" | "unknown" | "disabled";
  last_success_at?: string | null;
  evidence_at?: string | null;
  since?: string | null;
  purpose?: string | null;
  pending?: number;
  failed?: number;
  index_failed_count?: number;
  free_bytes?: number;
  interval?: number;
  next_due?: string | null;
  coverage_from?: string | null;
  gap?: number;
}

export interface Health {
  generation: string;
  observed_at: string;
  timezone: string;
  checks: HealthCheck[];
  active_incidents: Array<Evidence & { notification_id: number; opened_at: string }>;
  last_verified_backup?: VerifiedBackup | null;
  partial: boolean;
}

export interface Incident extends Evidence {
  first_seen_at: string;
  opened_at: string;
  last_seen_at: string;
  state: "active" | "resolved" | "stopped";
  resolved_at?: string | null;
  close_reason?: string | null;
  affected: string[];
  coverage?: {
    state: string; last_success_at?: string | null;
    coverage_from?: string | null; resumed_from?: string | null;
  };
}

export interface Attempt {
  attempt_id: string;
  call_id: string;
  ordinal: number;
  purpose: string;
  run_id?: string | null;
  root_run_id?: string | null;
  batch_index?: number | null;
  embedding_kind?: string | null;
  started_at: string;
  ended_at?: string | null;
  outcome: string;
  error_code?: string | null;
  http_status?: number | null;
  provider: string;
  requested_model?: string | null;
  routed_model: string;
  response_model?: string | null;
  input_tokens?: number | null;
  output_tokens?: number | null;
  cached_input_tokens?: number | null;
  usage_source: string;
  missing_reason?: string | null;
  price_version?: string | null;
  unit_rates?: { input_per_million: string; output_per_million?: string | null; cached_per_million?: string | null } | null;
  currency?: string | null;
  amount?: string | null;
  unpriced_reason?: string | null;
}

export interface UsageTotals {
  calls: number;
  attempts: number;
  usage_complete: number;
  priced: number;
  missing_usage: number;
  missing_price: number;
  unpriced: number;
  input_tokens: number | null;
  output_tokens: number | null;
  amounts: Record<string, string>;
}

export interface UsagePage {
  totals: UsageTotals;
  groups: Array<UsageTotals & { key: string | null }>;
  attempts: Attempt[];
  partial: boolean;
  gaps: Array<{ started_at: string; ended_at: string | null; reason_code: string }>;
  enabled_at: string | null;
  next_cursor: string | null;
}

export interface RunSummary {
  run_id: string;
  root_run_id?: string | null;
  started_at: string;
  ended_at?: string | null;
  state: string;
  purpose: string;
  reason_code?: string | null;
  partial: boolean;
}

export interface RunsPage {
  items: RunSummary[];
  partial: boolean;
  next_cursor: string | null;
}

export interface RunDetail extends RunSummary {
  committing: boolean;
  steps: Array<{
    sequence: number; kind: string; state: string; duration_ms?: number | null;
    reason_code?: string | null; evidence?: string;
  }>;
  issues: string[];
  log_evidence?: string[];
  attempts: Attempt[];
  related_runs: string[];
  legacy: Array<{
    sequence: number; occurred_at: string; input_tokens?: number | null; output_tokens?: number | null;
  }>;
  target?: OperationsTarget | null;
}

export type OperationsPath = "/health" | "/backup-status" | `/incidents/${number}`
  | `/runs/${string}` | `/runs?${string}` | `/usage?${string}`;

export class OperationsError extends Error {
  constructor(readonly status: number) {
    super(status === 403 ? "仅限已授权的本机工作台访问运行维护。"
      : status === 404 ? "记录不存在或已不可见。"
      : status === 422 ? "筛选条件或分页已失效，请重新查询。"
      : status === 503 ? "本机存储暂不可用，请稍后再查。"
      : "维护服务暂不可用，请稍后再查。");
  }
}

export async function operationsGet(path: OperationsPath, signal: AbortSignal) {
  if (!localOperations()) throw new OperationsError(403);
  const response = await apiFetch(`/api/v1/operations${path}`, { ...operationsRequest(), signal });
  // 不把服务端异常原文、文件路径或代理返回的网页展示给用户。
  if (!response.ok) throw new OperationsError(response.status === 401 ? 403 : response.status);
  return response;
}

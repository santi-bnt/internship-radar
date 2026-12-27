import type { JobPage, Stats } from "@/lib/types";
import type { Opportunity } from "@/lib/opportunities";

type UnknownRecord = Record<string, unknown>;

function record(value: unknown): value is UnknownRecord {
  return Boolean(value && typeof value === "object" && !Array.isArray(value));
}

function count(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value >= 0;
}

function summaryItem(value: unknown): boolean {
  return record(value)
    && typeof value.id === "number"
    && typeof value.program === "string"
    && typeof value.organization === "string"
    && typeof value.official_url === "string";
}

export function isStatsResponse(value: unknown): value is Stats {
  if (!record(value) || !record(value.opportunity_catalog)) return false;
  const catalog = value.opportunity_catalog;
  const evaluationQueue = catalog.evaluation_queue;
  return [
    value.total_jobs, value.new_jobs, value.apply_today, value.review,
    value.needs_verification, value.not_eligible, value.low_match, value.closed,
    value.priority_alerts, value.urgent, value.applications,
    catalog.total_unique, catalog.private_unique, catalog.shared_unique,
    catalog.guadalajara_zmg, catalog.public_verified_open,
    catalog.public_unknown_status_or_evidence, catalog.favorites,
  ].every(count)
    && record(catalog.by_country)
    && record(catalog.by_category)
    && (catalog.recommendations_status === "ready" || catalog.recommendations_status === "calculating" || catalog.recommendations_status === "failed")
    && record(evaluationQueue)
    && [evaluationQueue.ready, evaluationQueue.pending, evaluationQueue.queued, evaluationQueue.processing, evaluationQueue.failed].every(count)
    && Array.isArray(catalog.best_matches)
    && catalog.best_matches.every(summaryItem)
    && Array.isArray(catalog.recent)
    && catalog.recent.every(summaryItem);
}

export function isJobPageResponse(value: unknown): value is JobPage {
  return record(value)
    && Array.isArray(value.items)
    && count(value.total)
    && Number.isInteger(value.page)
    && Number(value.page) >= 1
    && Number.isInteger(value.page_size)
    && Number(value.page_size) >= 1;
}

export function isOpportunityPageResponse(value: unknown): value is { items: Opportunity[]; total: number; page: number; page_size: number } {
  return record(value)
    && Array.isArray(value.items)
    && value.items.every((item) => record(item)
      && typeof item.id === "number"
      && typeof item.program === "string"
      && typeof item.organization === "string"
      && typeof item.official_url === "string"
      && (item.fit_score === null || typeof item.fit_score === "number"))
    && count(value.total)
    && Number.isInteger(value.page)
    && Number(value.page) >= 1
    && Number.isInteger(value.page_size)
    && Number(value.page_size) >= 1;
}

export function dashboardCacheKey(ownerId: string | null, path: string): string | null {
  const owner = ownerId?.trim();
  if (!owner) return null;
  return `dashboard:${encodeURIComponent(owner)}:${path}`;
}

export function dashboardOwnerId(value: unknown): string | null {
  if (!record(value) || !record(value.user) || typeof value.user.primaryUserId !== "string") return null;
  const ownerId = value.user.primaryUserId.trim();
  return ownerId && ownerId.length <= 160 ? ownerId : null;
}

export class InFlightRequestKeys {
  private readonly active = new Set<string>();

  start(key: string): boolean {
    if (this.active.has(key)) return false;
    this.active.add(key);
    return true;
  }

  finish(key: string): void {
    this.active.delete(key);
  }
}

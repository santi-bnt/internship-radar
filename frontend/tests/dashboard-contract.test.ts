import { describe, expect, it } from "vitest";

import {
  dashboardCacheKey,
  dashboardOwnerId,
  InFlightRequestKeys,
  isJobPageResponse,
  isOpportunityPageResponse,
  isStatsResponse,
} from "@/lib/dashboard-contract";

const summary = {
  total_unique: 1412,
  private_unique: 0,
  shared_unique: 1412,
  by_country: { Mexico: 44, "United States": 356, Canada: 291 },
  by_category: { Industry: 1300, Research: 112 },
  guadalajara_zmg: 22,
  public_verified_open: 20,
  public_unknown_status_or_evidence: 100,
  favorites: 0,
  recommendations_status: "calculating",
  evaluation_queue: { ready: 0, pending: 1412, queued: 1412, processing: 0, failed: 0 },
  best_matches: [{ id: -1, program: "Research role", organization: "University", official_url: "https://example.org/role" }],
  recent: [],
};

const stats = {
  total_jobs: 10, new_jobs: 2, apply_today: 0, review: 1, needs_verification: 1,
  not_eligible: 0, low_match: 2, closed: 0, priority_alerts: 0, urgent: 0,
  applications: 1, last_update: null, latest_search_id: null, latest_search_status: null,
  latest_search_progress: null, latest_search_errors: "", opportunity_catalog: summary,
};

describe("dashboard response contracts", () => {
  it("accepts the current unified summary and rejects pre-catalog backend versions", () => {
    expect(isStatsResponse(stats)).toBe(true);
    const legacyStats = Object.fromEntries(
      Object.entries(stats).filter(([key]) => key !== "opportunity_catalog"),
    );
    expect(isStatsResponse(legacyStats)).toBe(false);
    expect(isStatsResponse({ ...stats, opportunity_catalog: { ...summary, total_unique: "1412" } })).toBe(false);
    expect(isStatsResponse({ ...stats, opportunity_catalog: { ...summary, evaluation_queue: { ...summary.evaluation_queue, failed: "one" } } })).toBe(false);
  });

  it("accepts a bounded page shape and rejects malformed rows container", () => {
    expect(isJobPageResponse({ items: [], total: 1412, page: 1, page_size: 24 })).toBe(true);
    expect(isJobPageResponse({ items: {}, total: 0, page: 1, page_size: 24 })).toBe(false);
  });

  it("accepts the unified opportunity projection used by the Dashboard queue", () => {
    const page = { items: [{ id: -5, program: "Research role", organization: "Institute", official_url: "https://example.org/role", fit_score: null }], total: 1, page: 1, page_size: 10 };
    expect(isOpportunityPageResponse(page)).toBe(true);
    expect(isOpportunityPageResponse({ ...page, items: [{ ...page.items[0], fit_score: "79" }] })).toBe(false);
  });

  it("scopes browser cache keys to a resolved user id", () => {
    expect(dashboardOwnerId({ user: { primaryUserId: "candidate-a" } })).toBe("candidate-a");
    expect(dashboardOwnerId({ user: { primaryUserId: "  " } })).toBeNull();
    expect(dashboardCacheKey("candidate-a", "/?country=Mexico")).not.toBe(
      dashboardCacheKey("candidate-b", "/?country=Mexico"),
    );
    expect(dashboardCacheKey(null, "/")).toBeNull();
  });

  it("deduplicates concurrent loads for the same owner and route only", () => {
    const requests = new InFlightRequestKeys();
    expect(requests.start("candidate-a:/stats")).toBe(true);
    expect(requests.start("candidate-a:/stats")).toBe(false);
    expect(requests.start("candidate-b:/stats")).toBe(true);
    requests.finish("candidate-a:/stats");
    expect(requests.start("candidate-a:/stats")).toBe(true);
  });
});

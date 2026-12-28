import { describe, expect, it } from "vitest";

import {
  buildResultsQuery,
  buildPriorityResultsQuery,
  buildDashboardOpportunityQuery,
  canShowSearchRunResults,
  dashboardResultsPath,
  EMPTY_CURRENT_FILTERS,
  DEFAULT_SEARCH_CRITERIA,
  readDashboardResultsState,
  readActiveSearchId,
  summarizeSearchCriteria,
  writeActiveSearchId,
} from "@/lib/job-search";

describe("job search state", () => {
  it("keeps visible offers until a custom discovery run has finished", () => {
    expect(canShowSearchRunResults({ search_type: "custom", status: "pending" })).toBe(false);
    expect(canShowSearchRunResults({ search_type: "custom", status: "running" })).toBe(false);
    expect(canShowSearchRunResults({ search_type: "custom", status: "completed" })).toBe(true);
    expect(canShowSearchRunResults({ search_type: "custom", status: "partial" })).toBe(true);
    expect(canShowSearchRunResults({ search_type: "custom", status: "failed" })).toBe(false);
    expect(canShowSearchRunResults({ search_type: "general", status: "completed" })).toBe(false);
  });

  it("persists a valid active search in the URL", () => {
    expect(readActiveSearchId("?search=42")).toBe(42);
    expect(readActiveSearchId("?search=invalid")).toBeNull();
    expect(writeActiveSearchId(42)).toBe("/?search=42");
    expect(writeActiveSearchId(null)).toBe("/");
  });

  it("scopes current-result filters without creating search criteria", () => {
    const query = buildResultsQuery(7, {
      q: "Oracle",
      minScore: "80",
      ratingOrder: "highest",
      remoteType: "Remote",
      eligibility: "ELIGIBLE",
      recommendation: "",
      date: "Last 7 days",
      targetGroup: "",
      country: "Mexico",
      metroArea: "",
      category: "",
    });
    const params = new URLSearchParams(query.split("?")[1]);
    expect(params.get("search_run_id")).toBe("7");
    expect(params.get("q")).toBe("Oracle");
    expect(params.get("search_fields")).toBe("listing");
    expect(params.get("remote_type")).toBe("Remote");
    expect(params.get("rating_order")).toBe("highest");
  });

  it("sends the Dashboard priority queue to the unified opportunity projection", () => {
    const query = buildPriorityResultsQuery({
      q: "google", minScore: "80", ratingOrder: "lowest", remoteType: "Remote",
      eligibility: "ELIGIBLE", recommendation: "Apply Today", date: "Last 7 days", targetGroup: "Semiconductors",
      country: "Mexico", metroArea: "Guadalajara ZMG", category: "Research Internship",
    });
    const params = new URLSearchParams(query.split("?")[1]);
    expect(query.startsWith("/api/opportunities/page?")).toBe(true);
    expect(params.get("q")).toBe("google");
    expect(params.get("page_size")).toBe("10");
    expect(params.get("min_score")).toBe("80");
    expect(params.get("sort")).toBe("Priority");
    expect(params.get("remote_type")).toBe("Remote");
    expect(params.get("profile_eligibility")).toBe("ELIGIBLE");
    expect(params.get("recommendation")).toBe("Apply Today");
    expect(params.get("date")).toBe("Last 7 days");
    expect(params.get("target_group")).toBe("Semiconductors");
    expect(params.get("country")).toBe("Mexico");
    expect(params.get("metro_area")).toBe("Guadalajara ZMG");
    expect(params.get("program_type")).toBe("Research Internship");
    expect(params.has("priority")).toBe(false);
    expect(params.has("include_ineligible")).toBe(false);
  });

  it("sends the selected rating order with current-result filters", () => {
    const query = buildResultsQuery(null, {
      q: "",
      minScore: "",
      ratingOrder: "lowest",
      remoteType: "",
      eligibility: "",
      recommendation: "",
      date: "Any date",
      targetGroup: "",
      country: "",
      metroArea: "",
      category: "",
    });
    expect(new URLSearchParams(query.split("?")[1]).get("rating_order")).toBe("lowest");
  });

  it("restores dashboard filters from the same URL used for a job-detail return", () => {
    const filters = {
      q: "Roblox",
      minScore: "80",
      ratingOrder: "lowest" as const,
      remoteType: "Remote",
      eligibility: "ELIGIBLE",
      recommendation: "",
      date: "Last 7 days",
      targetGroup: "Target companies",
      country: "Mexico",
      metroArea: "Guadalajara ZMG",
      category: "Research Internship",
    };
    const path = dashboardResultsPath(7, filters);
    expect(readDashboardResultsState(path.split("?")[1] ?? "")).toEqual({
      searchRunId: 7,
      filters,
      page: 1,
    });
  });

  it("routes the Dashboard table through the unified server-paged catalog with current filters", () => {
    const query = buildDashboardOpportunityQuery({
      q: "NXP", minScore: "70", ratingOrder: "highest", recommendation: "Apply Today",
      remoteType: "", eligibility: "ELIGIBLE", date: "Any date", targetGroup: "Semiconductors",
      country: "Mexico", metroArea: "Guadalajara ZMG", category: "Industry Internship",
    }, 3, 50);
    expect(query.startsWith("/api/opportunities/page?")).toBe(true);
    const params = new URLSearchParams(query.split("?")[1]);
    expect(params.get("page")).toBe("3");
    expect(params.get("page_size")).toBe("50");
    expect(params.get("sort")).toBe("Best Match");
    expect(params.get("country")).toBe("Mexico");
    expect(params.get("metro_area")).toBe("Guadalajara ZMG");
    expect(params.get("program_type")).toBe("Industry Internship");
  });

  it("preserves server pagination in the Dashboard return URL", () => {
    const path = dashboardResultsPath(4, { ...EMPTY_CURRENT_FILTERS, country: "Mexico" }, 3);
    const state = readDashboardResultsState(path.split("?")[1] ?? "");
    expect(state.page).toBe(3);
    expect(state.searchRunId).toBe(4);
    expect(state.filters.country).toBe("Mexico");
  });

  it("summarizes a remote LATAM search", () => {
    expect(
      summarizeSearchCriteria({
        ...DEFAULT_SEARCH_CRITERIA,
        work_models: ["REMOTE"],
        remote_scopes: ["MEXICO", "LATAM", "GLOBAL"],
        role_categories: ["SOFTWARE_ENGINEERING", "EMBEDDED_FIRMWARE"],
      }),
    ).toEqual(expect.arrayContaining([
      "Remote: Mexico, LATAM, Global",
      "Roles: Software, Embedded / Firmware",
    ]));
  });
});

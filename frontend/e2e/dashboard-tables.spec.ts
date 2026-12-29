import { expect, test } from "@playwright/test";

const opportunity = (id: number, program: string, score: number | null, kind: "public" | "private", status = "ready") => ({
  id,
  program,
  organization: kind === "public" ? "Synthetic Public Lab" : "Synthetic Private Company",
  country: "Mexico",
  city: "Guadalajara",
  location: "Guadalajara, Mexico",
  official_url: `https://example.test/${kind}/${id}`,
  application_url: `https://example.test/apply/${id}`,
  description: "Synthetic Playwright fixture.",
  research_areas: [],
  lab: "",
  professor: "",
  notes: "",
  program_type: "Industry Internship",
  international_eligibility: "Unknown",
  eligibility_notes: "Synthetic fixture.",
  funding: [],
  funding_notes: "",
  recommendation_letters: "Unknown",
  recommendation_notes: "",
  status: "Saved",
  priority: "High",
  favorite: false,
  undergraduate_eligible: "Unknown",
  citizenship_restriction: "Unknown",
  host_required: "Unknown",
  required_documents: [],
  deadline: null,
  deadline_at: null,
  deadline_notes: "",
  supporting_urls: [],
  fit_score: score,
  fit_reasons: [],
  created_at: "2026-12-20T00:00:00Z",
  updated_at: "2026-12-28T00:00:00Z",
  employment_type: "Internship",
  compatibility_level: "Eligible",
  compatibility_notes: "",
  current_publication_status: "Open",
  current_publication_checked_at: "2026-12-28T00:00:00Z",
  profile_evaluation: {
    score,
    eligibility_status: "ELIGIBLE",
    recommendation: score === null ? "Evaluation pending" : "Apply Now",
    reasons: [],
    matched_skills: ["Python"],
    missing_required_skills: [],
    calculation_status: status,
  },
  provenance: { kind, verified_on: "2026-12-28T00:00:00Z" },
});

const publicHigh = opportunity(-101, "Synthetic Public Robotics Internship", 94, "public");
const privateHigh = opportunity(201, "Synthetic Private Controls Internship", 86, "private");
const pending = opportunity(202, "Synthetic Pending Embedded Internship", null, "private", "pending");
const applied = { ...opportunity(203, "Synthetic Already Applied Internship", 99, "private"), application_status: "Applied" };

const stats = {
  total_jobs: 3, new_jobs: 0, apply_today: 0, review: 0, needs_verification: 0, not_eligible: 0,
  low_match: 0, closed: 0, priority_alerts: 2, urgent: 0, applications: 1, last_update: null,
  latest_search_id: null, latest_search_status: null, latest_search_progress: null, latest_search_errors: "",
  opportunity_catalog: {
    total_unique: 4, private_unique: 3, shared_unique: 1, by_country: { Mexico: 4 },
    by_category: { Industry: 4 }, guadalajara_zmg: 4, public_verified_open: 1,
    public_unknown_status_or_evidence: 0, favorites: 0, best_matches: [], recent: [],
    recommendations_status: "ready",
    evaluation_queue: { ready: 2, pending: 1, queued: 1, processing: 0, failed: 0 },
  },
};

test("authenticated local synthetic dashboard uses one ranked table for public and private rows", async ({ page }, testInfo) => {
  const consoleErrors: string[] = [];
  page.on("console", (message) => { if (message.type() === "error") consoleErrors.push(message.text()); });
  page.on("pageerror", (error) => consoleErrors.push(error.message));

  await page.route("**/api/auth/session", (route) => route.fulfill({ json: {
    user: { primaryUserId: "playwright-synthetic-owner", email: "playwright@example.test" },
  } }));
  await page.route("**/api/backend/api/profile", (route) => route.fulfill({ json: {
    full_name: "Synthetic Candidate", display_name: "Synthetic Candidate",
  } }));
  await page.route("**/api/backend/api/stats*", (route) => route.fulfill({ json: stats }));
  await page.route("**/api/backend/api/opportunities/page*", (route) => {
    const url = new URL(route.request().url());
    const priority = url.searchParams.get("sort") === "Priority";
    const items = priority ? [publicHigh, privateHigh] : [publicHigh, privateHigh, pending, applied];
    return route.fulfill({ json: { items, total: items.length, page: 1, page_size: priority ? 10 : 50 } });
  });

  await page.goto("/");
  await expect(page.getByRole("heading", { name: "Priority queue" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Saved job pipeline" })).toBeVisible();
  const tables = page.locator("table");
  await expect(tables).toHaveCount(2);
  const priority = tables.nth(0);
  const saved = tables.nth(1);
  const priorityHeaders = await priority.locator("thead th").allTextContents();
  const savedHeaders = await saved.locator("thead th").allTextContents();
  expect(priorityHeaders).toEqual(savedHeaders);
  expect(priorityHeaders.map((value) => value.trim())).toEqual(["Role", "Location", "Recommendation", "Score", "Open"]);
  expect(await priority.locator("tbody tr td:nth-child(4)").allTextContents()).toEqual(["94", "86"]);
  await expect(priority.getByText("Synthetic Public Robotics Internship")).toBeVisible();
  await expect(priority.getByText("Synthetic Private Controls Internship")).toBeVisible();
  await expect(priority.getByText("Synthetic Already Applied Internship")).toHaveCount(0);
  await expect(saved.getByText("Synthetic Pending Embedded Internship")).toBeVisible();
  await expect(saved.getByText("Evaluation pending")).toBeVisible();
  await expect(page.getByRole("region", { name: "Filter current results" })).toBeVisible();

  await page.screenshot({ path: testInfo.outputPath("dashboard-desktop-light.png"), fullPage: true });
  await page.emulateMedia({ colorScheme: "dark" });
  await page.screenshot({ path: testInfo.outputPath("dashboard-desktop-dark.png"), fullPage: true });
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.getByRole("heading", { name: "Priority queue" })).toBeVisible();
  expect(await page.evaluate(() => {
    const wrappers = [...document.querySelectorAll<HTMLElement>(".table-wrap")];
    return wrappers.length === 2 && wrappers.every((wrapper) =>
      getComputedStyle(wrapper).overflowX === "auto" && wrapper.clientWidth <= window.innerWidth
    );
  })).toBe(true);
  expect(await priority.locator("thead th").allTextContents()).toEqual(priorityHeaders);
  await page.screenshot({ path: testInfo.outputPath("dashboard-mobile-dark.png"), fullPage: true });
  await page.emulateMedia({ colorScheme: "light" });
  await page.screenshot({ path: testInfo.outputPath("dashboard-mobile-light.png"), fullPage: true });
  expect(consoleErrors).toEqual([]);
});

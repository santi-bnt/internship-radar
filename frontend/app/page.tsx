"use client";

import {
  AlertTriangle,
  BriefcaseBusiness,
  CalendarClock,
  CheckCircle2,
  CircleSlash2,
  Clock3,
  LoaderCircle,
  Radar,
  Search,
  Send,
  Siren,
} from "lucide-react";
import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";

import { CurrentResultsFilters } from "@/components/CurrentResultsFilters";
import { AddJobByUrl } from "@/components/AddJobByUrl";
import { UnifiedOpportunityTable } from "@/components/UnifiedOpportunityTable";
import { SearchResultsHeader } from "@/components/SearchResultsHeader";
import { api, ApiError, formatDate } from "@/lib/api";
import {
  buildDashboardOpportunityQuery,
  buildPriorityResultsQuery,
  dashboardResultsPath,
  EMPTY_CURRENT_FILTERS,
  readDashboardResultsState,
} from "@/lib/job-search";
import type { CurrentResultFilters } from "@/lib/job-search";
import {
  BACKEND_STARTUP_RETRY_DELAY_MS,
  formatStartupElapsed,
  isRetriableStartupError,
  startupRetryDelayMs,
} from "@/lib/startup";
import {
  dashboardCacheKey,
  dashboardOwnerId,
  InFlightRequestKeys,
  isOpportunityPageResponse,
  isStatsResponse,
} from "@/lib/dashboard-contract";
import { readRouteData, writeRouteData } from "@/lib/route-data-cache";
import type {
  SearchRun,
  Stats,
  Profile,
} from "@/lib/types";
import type { Opportunity } from "@/lib/opportunities";

type StartupState = "starting" | "retrying" | "ready" | "error";

const emptyStats: Stats = {
  total_jobs: 0,
  new_jobs: 0,
  apply_today: 0,
  review: 0,
  needs_verification: 0,
  not_eligible: 0,
  low_match: 0,
  closed: 0,
  priority_alerts: 0,
  urgent: 0,
  applications: 0,
  last_update: null,
  latest_search_id: null,
  latest_search_status: null,
  latest_search_progress: null,
  latest_search_errors: "",
  opportunity_catalog: {
    total_unique: 0, private_unique: 0, shared_unique: 0, by_country: {}, by_category: {},
    guadalajara_zmg: 0, public_verified_open: 0, public_unknown_status_or_evidence: 0,
    favorites: 0, recommendations_status: "calculating",
    evaluation_queue: { ready: 0, pending: 0, queued: 0, processing: 0, failed: 0 },
    best_matches: [], recent: [],
  },
};

type OpportunityPage = { items: Opportunity[]; total: number; page: number; page_size: number };
const emptyOpportunityPage = (pageSize: number): OpportunityPage => ({ items: [], total: 0, page: 1, page_size: pageSize });

type DashboardData = {
  stats: Stats;
  jobs: OpportunityPage;
  priorityJobs: OpportunityPage;
  activeSearchRun: SearchRun | null;
};

class DashboardContractError extends Error {
  constructor() {
    super("The backend returned a dashboard response that this frontend version cannot read. Reload after the services finish updating.");
    this.name = "DashboardContractError";
  }
}

export default function DashboardPage() {
  const [stats, setStats] = useState<Stats>(emptyStats);
  const [jobs, setJobs] = useState<OpportunityPage>(emptyOpportunityPage(50));
  const [priorityJobs, setPriorityJobs] = useState<OpportunityPage>(emptyOpportunityPage(10));
  const [loading, setLoading] = useState(true);
  const [message, setMessage] = useState("");
  const [activeSearchRunId, setActiveSearchRunId] = useState<number | null | undefined>(undefined);
  const [activeSearchRun, setActiveSearchRun] = useState<SearchRun | null>(null);
  const [candidateName, setCandidateName] = useState("Candidate");
  const [resultFilters, setResultFilters] = useState<CurrentResultFilters>({ ...EMPTY_CURRENT_FILTERS });
  const [tablePage, setTablePage] = useState(1);
  const [startupState, setStartupState] = useState<StartupState>("starting");
  const [startupElapsedMs, setStartupElapsedMs] = useState(0);
  const [startupAttempts, setStartupAttempts] = useState(0);
  const [startupRetryMs, setStartupRetryMs] = useState(BACKEND_STARTUP_RETRY_DELAY_MS);
  const [startupErrorStatus, setStartupErrorStatus] = useState<number | null>(null);
  const [ownerScope, setOwnerScope] = useState<string | null>(null);
  const [ownerScopeReady, setOwnerScopeReady] = useState(false);
  const [hasValidDashboardData, setHasValidDashboardData] = useState(false);
  const startupStartedAt = useRef(Date.now());
  const initialLoadPending = useRef(true);
  const latestLoad = useRef(0);
  const lastFocusRefresh = useRef(0);
  const inFlightLoads = useRef(new InFlightRequestKeys());

  useEffect(() => {
    let cancelled = false;
    fetch("/api/auth/session", { cache: "no-store", credentials: "same-origin" })
      .then(async (response) => {
        if (!response.ok) throw new Error("session unavailable");
        return response.json() as Promise<unknown>;
      })
      .then((session) => {
        if (cancelled) return;
        setOwnerScope(dashboardOwnerId(session));
        setOwnerScopeReady(true);
      })
      .catch(() => {
        if (cancelled) return;
        setOwnerScope(null);
        setOwnerScopeReady(true);
      });
    return () => { cancelled = true; };
  }, []);

  useEffect(() => {
    api<Profile>("/api/profile")
      .then((profile) => setCandidateName(profile.display_name || profile.full_name.split(/\s+/)[0] || "Candidate"))
      .catch(() => setCandidateName("Candidate"));
  }, []);

  useEffect(() => {
    const syncFromUrl = () => {
      const state = readDashboardResultsState(window.location.search);
      setActiveSearchRunId(state.searchRunId);
      setResultFilters(state.filters);
      setTablePage(state.page);
    };
    syncFromUrl();
    window.addEventListener("popstate", syncFromUrl);
    return () => window.removeEventListener("popstate", syncFromUrl);
  }, []);

  useEffect(() => {
    if (startupState !== "starting" && startupState !== "retrying") return;
    const timer = window.setInterval(() => {
      setStartupElapsedMs(Date.now() - startupStartedAt.current);
    }, 100);
    return () => window.clearInterval(timer);
  }, [startupState]);

  useEffect(() => {
    if (activeSearchRunId === undefined) return;
    const path = dashboardResultsPath(activeSearchRunId, resultFilters, tablePage);
    if (`${window.location.pathname}${window.location.search}` !== path) {
      window.history.replaceState(window.history.state, "", path);
    }
  }, [activeSearchRunId, resultFilters, tablePage]);

  const load = useCallback(async () => {
    if (activeSearchRunId === undefined || !ownerScopeReady) return;
    const currentPath = dashboardResultsPath(activeSearchRunId, resultFilters, tablePage);
    const cacheKey = dashboardCacheKey(ownerScope, currentPath);
    const requestSignature = cacheKey ?? `uncached:${currentPath}`;
    if (!inFlightLoads.current.start(requestSignature)) return;
    const requestId = ++latestLoad.current;
    const initialLoad = initialLoadPending.current;
    const cacheCandidate = cacheKey ? readRouteData<DashboardData>(cacheKey) : null;
    const cached = cacheCandidate
      && isStatsResponse(cacheCandidate.stats)
      && isOpportunityPageResponse(cacheCandidate.jobs)
      && isOpportunityPageResponse(cacheCandidate.priorityJobs)
      ? cacheCandidate
      : null;
    if (initialLoad) setStartupAttempts((attempts) => attempts + 1);
    if (cached) {
      setStats(cached.stats);
      setJobs(cached.jobs);
      setPriorityJobs(cached.priorityJobs);
      setActiveSearchRun(cached.activeSearchRun);
      setHasValidDashboardData(true);
    } else {
      // Never show the previous query's priority cards under a new filter.
      setPriorityJobs(emptyOpportunityPage(10));
    }
    setLoading(!cached);
    try {
      const scope = activeSearchRunId ? `?search_run_id=${activeSearchRunId}` : "";
      const statsPath = `/api/stats${scope}`;
      const jobsPath = buildDashboardOpportunityQuery(resultFilters, tablePage, 50);
      const priorityPath = buildPriorityResultsQuery(resultFilters);
      // Stagger dashboard reads so the small production database is not hit
      // by four simultaneous sessions whenever the screen refreshes.
      const statsData = await api<Stats>(statsPath);
      const jobsData = await api<OpportunityPage>(jobsPath);
      const priorityData = await api<OpportunityPage>(priorityPath);
      const runData = activeSearchRunId
        ? await api<SearchRun>(`/api/search-runs/${activeSearchRunId}`)
        : null;
      if (requestId !== latestLoad.current) return;
      if (!isStatsResponse(statsData) || !isOpportunityPageResponse(jobsData) || !isOpportunityPageResponse(priorityData)) {
        throw new DashboardContractError();
      }
      setStats(statsData);
      setJobs(jobsData);
      setPriorityJobs(priorityData);
      setActiveSearchRun(runData);
      setHasValidDashboardData(true);
      if (cacheKey) {
        writeRouteData(cacheKey, {
          stats: statsData,
          jobs: jobsData,
          priorityJobs: priorityData,
          activeSearchRun: runData,
        });
      }
      if (initialLoad) {
        setStartupElapsedMs(Date.now() - startupStartedAt.current);
        setStartupState("ready");
        setStartupErrorStatus(null);
        initialLoadPending.current = false;
      }
    } catch (error) {
      if (requestId !== latestLoad.current) return;
      const elapsedMs = Date.now() - startupStartedAt.current;
      const errorStatus = error instanceof ApiError ? error.status : null;
      if (initialLoad) setStartupErrorStatus(errorStatus);
      if (initialLoad && isRetriableStartupError(error, elapsedMs)) {
        setStartupElapsedMs(elapsedMs);
        setStartupRetryMs(startupRetryDelayMs(error, elapsedMs));
        setStartupState("retrying");
        setMessage("");
        return;
      }
      if (initialLoad) {
        setStartupElapsedMs(elapsedMs);
        setStartupState("error");
        initialLoadPending.current = false;
      }
      if (!cached) {
        setJobs(emptyOpportunityPage(50));
        setPriorityJobs(emptyOpportunityPage(10));
        setHasValidDashboardData(false);
      }
      setMessage(errorStatus === 401
        ? "Your session expired. Sign in again to load your dashboard."
        : error instanceof Error ? error.message : "Could not reach the API.");
    } finally {
      inFlightLoads.current.finish(requestSignature);
      if (requestId === latestLoad.current && !initialLoadPending.current) setLoading(false);
    }
  }, [activeSearchRunId, ownerScope, ownerScopeReady, resultFilters, tablePage]);

  useEffect(() => {
    if (activeSearchRunId === undefined || !ownerScopeReady) return;
    const delay = resultFilters.q ? 220 : 0;
    const timer = window.setTimeout(() => void load(), delay);
    return () => window.clearTimeout(timer);
  }, [activeSearchRunId, load, ownerScopeReady, resultFilters.q, tablePage]);

  useEffect(() => {
    const refreshWhenVisible = () => {
      if (document.visibilityState !== "visible") return;
      const now = Date.now();
      if (now - lastFocusRefresh.current < 1000) return;
      lastFocusRefresh.current = now;
      void load();
    };
    window.addEventListener("focus", refreshWhenVisible);
    document.addEventListener("visibilitychange", refreshWhenVisible);
    return () => {
      window.removeEventListener("focus", refreshWhenVisible);
      document.removeEventListener("visibilitychange", refreshWhenVisible);
    };
  }, [load, ownerScopeReady]);

  useEffect(() => {
    if (startupState !== "retrying" || !initialLoadPending.current) return;
    const timer = window.setTimeout(() => {
      setStartupState("starting");
      void load();
    }, startupRetryMs);
    return () => window.clearTimeout(timer);
  }, [load, startupRetryMs, startupState]);

  function setActiveRun(run: SearchRun | null) {
    const id = run?.id ?? null;
    window.history.pushState({}, "", dashboardResultsPath(id, EMPTY_CURRENT_FILTERS));
    setTablePage(1);
    setActiveSearchRunId(id);
    setActiveSearchRun(run);
    setResultFilters({ ...EMPTY_CURRENT_FILTERS });
  }

  const cards = [
    { label: "New this week", value: stats.new_jobs, icon: Radar, tone: "blue" },
    { label: "Apply today", value: stats.apply_today, icon: CheckCircle2, tone: "green" },
    { label: "Priority alerts", value: stats.priority_alerts, icon: Siren, tone: "priority" },
    { label: "Needs review", value: stats.review, icon: AlertTriangle, tone: "amber" },
    { label: "Needs verification", value: stats.needs_verification, icon: Radar, tone: "violet" },
    { label: "Not eligible", value: stats.not_eligible, icon: CircleSlash2, tone: "red" },
  ];
  const catalog = hasValidDashboardData ? stats.opportunity_catalog : null;
  const catalogNumber = (value: number | undefined) => loading || !hasValidDashboardData ? "—" : (value ?? 0).toLocaleString();
  const summaryLink = (item: { id: number }) => `/opportunities/${item.id}`;

  return (
    <>
      <header className="page-header">
        <div>
          <p className="eyebrow">Candidate overview</p>
          <h1>Good morning, {candidateName}</h1>
          <p className="page-subtitle">
            {activeSearchRun ? "The selected source scan is shown separately; this dashboard keeps the full shared and saved opportunity view." : "Browse and filter shared and saved opportunities."}
          </p>
        </div>
        <div className="header-actions">
          <AddJobByUrl />
          <Link className="button secondary search-jobs-button" href="/jobs">
            <Search size={17} />
            Search Jobs
          </Link>
        </div>
      </header>

      {startupState !== "ready" && (
        <div className={`startup-timer ${startupState}`} role="status" aria-live="polite">
          {startupState === "starting" || startupState === "retrying" ? <LoaderCircle size={17} className="spin" /> : <AlertTriangle size={17} />}
          <div>
            <strong>{startupState === "starting" ? "Connecting to secure cloud services" : startupState === "retrying" && startupErrorStatus === 429 ? "API is temporarily busy" : startupState === "retrying" ? "Render is still waking up" : startupErrorStatus === 429 ? "API request limit did not clear" : "Backend did not respond"}</strong>
            <span>{startupState === "error" ? "Automatic retries stopped. Reload the page to try again." : startupErrorStatus === 429 ? `Retrying automatically. Attempt ${Math.max(1, startupAttempts)}.` : `Free hosting may need up to 60 seconds after inactivity. Attempt ${Math.max(1, startupAttempts)}.`}</span>
          </div>
          <time dateTime={`PT${Math.ceil(startupElapsedMs / 1000)}S`}><Clock3 size={14} />{formatStartupElapsed(startupElapsedMs)}</time>
        </div>
      )}

      {message && <div className="notice" role="status">{message}</div>}

      {activeSearchRun && (
        <SearchResultsHeader
          run={activeSearchRun}
          onClear={() => setActiveRun(null)}
        />
      )}

      <section className="stats-grid" aria-label="Pipeline statistics">
        {cards.map(({ label, value, icon: Icon, tone }) => (
          <div className="stat-card" key={label}>
            <span className={`stat-icon ${tone}`}><Icon size={18} /></span>
            <div><strong>{loading || !hasValidDashboardData ? "—" : value}</strong><span>{label}</span></div>
          </div>
        ))}
      </section>

      <section className="catalog-dashboard content-section" aria-labelledby="catalog-dashboard-title">
        <div className="section-heading">
          <div><p className="eyebrow">Unified opportunity source</p><h2 id="catalog-dashboard-title">Opportunity landscape</h2><p>Shared public postings and your own tracked opportunities, deduplicated for this view.</p></div>
          <Link className="button secondary" href="/opportunities">Browse all opportunities</Link>
        </div>
        <div className="catalog-metrics">
          <div><strong>{catalogNumber(catalog?.total_unique)}</strong><span>Unique opportunities</span></div>
          <div><strong>{catalogNumber(catalog?.by_country.Mexico)}</strong><span>Mexico</span></div>
          <div><strong>{catalogNumber(catalog?.guadalajara_zmg)}</strong><span>Guadalajara ZMG</span></div>
          <div><strong>{catalogNumber(catalog?.by_country["United States"])}</strong><span>United States</span></div>
          <div><strong>{catalogNumber(catalog?.by_country.Canada)}</strong><span>Canada</span></div>
          <div><strong>{catalogNumber(catalog?.by_category.Industry)}</strong><span>Industry</span></div>
          <div><strong>{catalogNumber(catalog?.by_category.Research)}</strong><span>Research</span></div>
          <div><strong>{catalogNumber(catalog?.public_verified_open)}</strong><span>Verified open</span></div>
          <div><strong>{catalogNumber(catalog?.public_unknown_status_or_evidence)}</strong><span>Pending verification</span></div>
          <div><strong>{catalogNumber(catalog?.favorites)}</strong><span>Your favorites</span></div>
          <div><strong>{catalogNumber(stats.applications)}</strong><span>Your applications</span></div>
        </div>
        <div className="catalog-highlights">
          <div><h3>Recently added</h3>{catalog?.recent.length ? catalog.recent.map((item) => <Link key={`${item.id}:${item.official_url}`} href={summaryLink(item)}><strong>{item.program}</strong><span>{item.organization} · {item.country} · {item.status}</span></Link>) : <p className="muted">{hasValidDashboardData ? "No recent opportunities." : "Waiting for a valid dashboard response."}</p>}</div>
        </div>
        <p className="muted">Unknown or older than 30 days evidence is shown as pending and excluded from verified open counts. Evaluations: {catalog?.evaluation_queue.ready ?? 0} ready, {catalog?.evaluation_queue.queued ?? 0} queued, {catalog?.evaluation_queue.processing ?? 0} processing, {catalog?.evaluation_queue.failed ?? 0} failed.</p>
      </section>

      <CurrentResultsFilters value={resultFilters} onChange={(next) => { setTablePage(1); setResultFilters(next); }} />

      <section className="content-section priority-section" aria-labelledby="priority-queue-title">
        <div className="section-heading">
          <div><h2 id="priority-queue-title"><Siren size={17} /> Priority queue</h2><p>Shortlist ranked by current fit, eligibility, deadlines, target-company relevance, freshness and your application state.</p></div>
          <span className="priority-summary">{priorityJobs.total.toLocaleString()} matching</span>
        </div>
        {priorityJobs.items.length ? <div className="opportunity-grid">
          {priorityJobs.items.map((item) => <article className="card opportunity-card" key={item.id}>
            <div className="opportunity-card-top"><span className="opportunity-badge">{item.country || "Unknown"}</span><strong className="opportunity-score">{item.fit_score === null ? "Evaluation pending" : <>{item.fit_score}<small>/100 fit</small></>}</strong></div>
            <h3><Link href={`/opportunities/${item.id}`}>{item.program}</Link></h3>
            <p className="opportunity-org">{item.organization}{item.location ? ` · ${item.location}` : ""}</p>
            <p className="opportunity-caption">{item.program_type} · {item.status}</p>
            <p className="opportunity-caption">Eligibility: {item.profile_evaluation?.eligibility_status || "UNKNOWN"} · {item.profile_evaluation?.recommendation || "Review profile"}</p>
            {item.priority_reasons?.length ? <p className="opportunity-caption">Why highlighted: {item.priority_reasons.join(" · ")}</p> : null}
            <Link className="button secondary" href={`/opportunities/${item.id}`}>View opportunity</Link>
          </article>)}
        </div> : <p className="muted">{loading ? "Loading ranked opportunities…" : "No opportunities match the current filters."}</p>}
      </section>

      <section className="content-section">
        <div className="section-heading">
          <div>
            <h2>Saved job pipeline</h2>
            <p>Public catalog opportunities and your private saved jobs, deduplicated and ranked by the current persistent profile evaluation.</p>
          </div>
          <Link href="/jobs" className="text-link">View saved jobs <BriefcaseBusiness size={16} /></Link>
        </div>
        <div className="filter-row current-company-filters" aria-label="Quick company filters">
          <span>Current results:</span>
          {["", "Target companies", "Oracle", "Semiconductors", "Cloud and data", "Robotics and automotive", "Other companies"].map((group) => (
            <button key={group || "all"} className={`button ${resultFilters.targetGroup === group ? "primary" : "ghost"}`} onClick={() => { setTablePage(1); setResultFilters((current) => ({ ...current, targetGroup: group })); }}>{group || "All companies"}</button>
          ))}
        </div>
        {loading ? (
          <div className="empty-state">Loading your radar…</div>
        ) : (
          <UnifiedOpportunityTable opportunities={jobs.items} />
        )}
        <div className="section-heading dashboard-pagination">
          <span>{jobs.total.toLocaleString()} matching opportunities · showing page {jobs.page} of {Math.max(1, Math.ceil(jobs.total / jobs.page_size))}</span>
          <div className="filter-row">
            <button className="button ghost" disabled={tablePage <= 1 || loading} onClick={() => setTablePage((current) => Math.max(1, current - 1))}>Previous</button>
            <button className="button ghost" disabled={tablePage >= Math.max(1, Math.ceil(jobs.total / jobs.page_size)) || loading} onClick={() => setTablePage((current) => current + 1)}>Next</button>
          </div>
          <Link className="text-link" href={`/opportunities?${new URLSearchParams({
            ...(resultFilters.country ? { country: resultFilters.country } : {}),
            ...(resultFilters.metroArea ? { metro_area: resultFilters.metroArea } : {}),
            ...(resultFilters.category ? { program_type: resultFilters.category } : {}),
            ...(resultFilters.targetGroup ? { target_group: resultFilters.targetGroup } : {}),
          }).toString()}`}>Open all filtered results</Link>
        </div>
      </section>

      <section className="dashboard-strip">
        <div><CalendarClock size={18} /><span>Last source update</span><strong>{formatDate(stats.last_update)}</strong>{stats.latest_search_errors && <small>{stats.latest_search_errors}</small>}</div>
        <div><BriefcaseBusiness size={18} /><span>{activeSearchRun ? "Search results" : "Total tracked"}</span><strong>{!hasValidDashboardData ? "—" : activeSearchRun ? activeSearchRun.result_count : stats.total_jobs} jobs</strong></div>
        <Link href="/applications" className="button secondary"><Send size={16} /> Open application tracker</Link>
      </section>

    </>
  );
}

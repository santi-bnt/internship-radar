"use client";

import { useEffect, useState } from "react";

import { api } from "@/lib/api";

type PublicOpportunity = {
  source_key: string;
  external_key: string;
  company: string;
  title: string;
  description: string;
  location: string;
  country: string;
  category: string;
  official_url: string;
  posted_date: string | null;
  deadline: string | null;
  status: string;
  evidence_source: string;
  evidence_url: string;
  evidence_checked_at: string | null;
};
type PublicOpportunityPage = { items: PublicOpportunity[]; total: number; page: number; page_size: number };

export default function PublicCatalogPage() {
  const [items, setItems] = useState<PublicOpportunity[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [q, setQ] = useState("");
  const [country, setCountry] = useState("");
  const [category, setCategory] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    const params = new URLSearchParams({ page: String(page), page_size: "25" });
    if (q.trim()) params.set("q", q.trim());
    if (country) params.set("country", country);
    if (category) params.set("category", category);
    setLoading(true);
    void api<PublicOpportunityPage>(`/api/public-opportunities?${params}`, { signal: controller.signal })
      .then((result) => { setItems(result.items); setTotal(result.total); setError(""); })
      .catch((caught) => { if (!controller.signal.aborted) setError(caught instanceof Error ? caught.message : "Could not load public opportunities."); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [category, country, page, q]);

  return (
    <>
      <header className="page-header">
        <div>
          <p className="eyebrow">Shared public listings</p>
          <h1>Public Opportunity Catalog</h1>
          <p className="page-subtitle">{total.toLocaleString()} public listings. Personal profiles and application data are not part of this catalog.</p>
        </div>
      </header>
      <section className="card" aria-label="Catalog filters">
        <div className="form-grid">
          <label>Search<input value={q} onChange={(event) => { setPage(1); setQ(event.target.value); }} placeholder="Company, title, description" /></label>
          <label>Country<input value={country} onChange={(event) => { setPage(1); setCountry(event.target.value); }} placeholder="Mexico, United States, Canada" /></label>
          <label>Category<select value={category} onChange={(event) => { setPage(1); setCategory(event.target.value); }}><option value="">All</option><option value="job">Industry</option><option value="research">Research</option></select></label>
        </div>
      </section>
      {error && <p className="error-banner" role="alert">{error}</p>}
      {loading ? <p className="muted">Loading public opportunities…</p> : (
        <section className="card-list" aria-live="polite">
          {items.map((item) => (
            <article className="card" key={`${item.source_key}:${item.external_key}`}>
              <div className="header-actions"><span className="eyebrow">{item.category === "research" ? "Research" : item.category === "ai_fellowship" ? "AI Fellowship" : "Industry"}</span><span className="muted">{item.status}</span></div>
              <h2>{item.title}</h2>
              <p><strong>{item.company}</strong>{item.location ? ` · ${item.location}` : ""}{item.country ? ` · ${item.country}` : ""}</p>
              {item.description && <p className="public-description">{item.description}</p>}
              <div className="header-actions">
                <a className="button" href={item.official_url} target="_blank" rel="noopener noreferrer">Official posting</a>
                {item.evidence_url && <a className="button secondary" href={item.evidence_url} target="_blank" rel="noopener noreferrer">Evidence: {item.evidence_source || "source"}</a>}
                {item.deadline && <span className="muted">Deadline: {item.deadline}</span>}
              </div>
            </article>
          ))}
          {items.length === 0 && <p className="muted">No public opportunities match these filters.</p>}
        </section>
      )}
      <footer className="header-actions">
        <button className="button secondary" disabled={page <= 1 || loading} onClick={() => setPage((value) => value - 1)}>Previous</button>
        <span className="muted">Page {page} of {Math.max(1, Math.ceil(total / 25))}</span>
        <button className="button secondary" disabled={loading || page * 25 >= total} onClick={() => setPage((value) => value + 1)}>Next</button>
      </footer>
    </>
  );
}

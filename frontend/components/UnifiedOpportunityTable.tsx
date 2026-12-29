import { ArrowUpRight, BadgeCheck, MapPin, Siren } from "lucide-react";
import Link from "next/link";

import { EligibilityBadge } from "@/components/EligibilityBadge";
import { StatusBadge } from "@/components/StatusBadge";
import { formatDate } from "@/lib/api";
import { isGuadalajaraMetro } from "@/lib/opportunities";
import type { Opportunity } from "@/lib/opportunities";
import type { EligibilityState } from "@/lib/types";

function recommendation(opportunity: Opportunity): string {
  return opportunity.profile_evaluation?.recommendation || "Evaluation pending";
}

export function UnifiedOpportunityTable({
  opportunities,
  empty = "No opportunities match these filters.",
}: {
  opportunities: Opportunity[];
  empty?: string;
}) {
  if (!opportunities.length) return <div className="empty-state">{empty}</div>;

  return (
    <div className="table-wrap">
      <table>
        <thead>
          <tr>
            <th>Role</th>
            <th>Location</th>
            <th>Recommendation</th>
            <th className="number-cell">Score</th>
            <th><span className="sr-only">Open</span></th>
          </tr>
        </thead>
        <tbody>
          {opportunities.map((opportunity) => {
            const evaluation = opportunity.profile_evaluation;
            const score = evaluation?.score ?? opportunity.fit_score;
            const checked = opportunity.current_publication_checked_at || opportunity.provenance?.verified_on;
            const verifiedOpen = opportunity.current_publication_status === "Open";
            const action = recommendation(opportunity);
            const metro = isGuadalajaraMetro(opportunity.city, opportunity.location);
            const manualPriority = opportunity.priority_reasons?.some((reason) => reason === "Pinned by you" || reason.startsWith("Marked "));
            return (
              <tr key={opportunity.id}>
                <td>
                  <div className="job-title-line">
                    <Link className="job-link" href={`/opportunities/${opportunity.id}`}>{opportunity.program}</Link>
                    {manualPriority && <span className="priority-pill"><Siren size={12} />Your priority</span>}
                    {opportunity.provenance?.kind === "shared_public_catalog" && <span className="priority-pill">Shared catalog</span>}
                  </div>
                  <span className="subtext">{opportunity.organization}</span>
                  <div className="job-source-badges">
                    {metro && <span>Guadalajara Metro</span>}
                    {opportunity.location?.toLowerCase().includes("remote") && <span>Remote</span>}
                    {opportunity.program_type.includes("Research") && <span>Research</span>}
                    {verifiedOpen && <span>Verified open</span>}
                    {!verifiedOpen && <span>Publication status unknown or stale</span>}
                  </div>
                </td>
                <td>
                  <span className="location"><MapPin size={14} />{opportunity.location || opportunity.city || opportunity.country}</span>
                  <span className="subtext">{opportunity.program_type}</span>
                  <span className="subtext">Country: {opportunity.country || "Unknown"}</span>
                </td>
                <td>
                  <StatusBadge value={action} />
                  <EligibilityBadge value={(evaluation?.eligibility_status || "UNKNOWN") as EligibilityState} />
                  <span className="verification-line">
                    {verifiedOpen ? <><BadgeCheck size={12} /> Officially verified</> : "Needs verification"}
                  </span>
                  <span className="subtext">Last verified: {checked ? formatDate(checked) : "Pending"}</span>
                </td>
                <td className="number-cell score-number">{score === null || score === undefined ? "—" : Math.round(score)}</td>
                <td className="icon-cell">
                  <Link href={`/opportunities/${opportunity.id}`} className="icon-button" aria-label={`Open ${opportunity.program}`}>
                    <ArrowUpRight size={17} />
                  </Link>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

"use client";

import { BadgeCheck, Mail, Plus, Save, Send, Trash2, UserRound } from "lucide-react";
import { useCallback, useEffect, useState } from "react";

import { api } from "@/lib/api";
import ApplicationProfileSection from "@/components/ApplicationProfileSection";
import type { EmailActionResult, LanguageCredential, Profile, ResumeProfile, VerifiedSkillGroup } from "@/lib/types";

function linesToMap(text: string): Record<string, string> {
  return Object.fromEntries(
    text
      .split("\n")
      .map((line) => line.split(":"))
      .filter(([key, ...rest]) => key.trim() && rest.join(":").trim())
      .map(([key, ...rest]) => [key.trim(), rest.join(":").trim()]),
  );
}

function parseCourseworkLines(text: string): Array<string | Record<string, unknown>> {
  return text.split("\n").map((value) => value.trim()).filter(Boolean).map((value) => {
    try {
      const parsed: unknown = JSON.parse(value);
      return parsed && typeof parsed === "object"
        ? parsed as Record<string, unknown>
        : value;
    } catch {
      return value;
    }
  });
}

function isSantiagoResumeProfile(profile: ResumeProfile): boolean {
  try {
    const url = new URL(profile.github_url);
    return url.hostname.toLowerCase() === "github.com"
      && url.pathname.replace(/\/$/, "").toLowerCase() === "/santi-bnt";
  } catch {
    return false;
  }
}

function hasTukiProject(projects: Array<Record<string, unknown>>): boolean {
  return projects.some((project) => {
    const name = String(project.name ?? project.title ?? project.short_name ?? "")
      .toLowerCase().replace(/[^a-z0-9]/g, "");
    const repository = String(project.repository_url ?? project.github_url ?? project.url ?? "")
      .toLowerCase().replace(/\.git\/?$/, "").replace(/\/$/, "");
    return name === "tuki"
      || name === "tukifivefingerrobotichanddigitaltwin"
      || (name.startsWith("tuki") && /(robotichand|digitaltwin|fivefinger)/.test(name))
      || repository === "https://github.com/santi-bnt/t.u.k.i.";
  });
}

function hasCutyProject(projects: Array<Record<string, unknown>>): boolean {
  return projects.some((project) => {
    const name = String(project.name ?? project.title ?? project.short_name ?? project.display_name ?? "")
      .toLowerCase().replace(/[^a-z0-9]/g, "");
    const repository = String(project.repository_url ?? project.github_url ?? project.url ?? "")
      .toLowerCase().replace(/\.git\/?$/, "").replace(/\/$/, "");
    return ["cuty", "cutydesktopcompanionrobot", "cutycompanionrobot", "companionunitthatyaps", "cutycompanionunitthatyaps", "cuteutilitythatyaps"].includes(name)
      || (name.startsWith("cuty") && /(robot|companion|yaps)/.test(name))
      || repository === "https://github.com/santi-bnt/c.u.t.y";
  });
}

export default function ProfilePage() {
  const [profile, setProfile] = useState<Profile | null>(null);
  const [message, setMessage] = useState("");
  const [saving, setSaving] = useState(false);
  const [testingEmail, setTestingEmail] = useState(false);
  const [resumeProfile, setResumeProfile] = useState<ResumeProfile | null>(null);
  const [verifiedSkillGroups, setVerifiedSkillGroups] = useState<VerifiedSkillGroup[]>([]);
  const [attachingTuki, setAttachingTuki] = useState(false);
  const [attachingCuty, setAttachingCuty] = useState(false);

  const loadVerifiedSkills = useCallback(async () => {
    setVerifiedSkillGroups(
      await api<VerifiedSkillGroup[]>("/api/resume-profile/verified-skills"),
    );
  }, []);

  useEffect(() => {
    api<Profile>("/api/profile")
      .then(setProfile)
      .catch((error: Error) => setMessage(error.message));
    api<ResumeProfile>("/api/resume-profile")
      .then(setResumeProfile)
      .catch((error: Error) => setMessage(error.message));
    void loadVerifiedSkills().catch((error: Error) => setMessage(error.message));
  }, [loadVerifiedSkills]);

  function update<K extends keyof Profile>(key: K, value: Profile[K]) {
    setProfile((current) => (current ? { ...current, [key]: value } : current));
  }

  async function saveProfile() {
    if (!profile) return;
    setSaving(true);
    const payload = Object.fromEntries(
      Object.entries(profile).filter(([key]) => !["id", "updated_at"].includes(key)),
    );
    try {
      setProfile(await api<Profile>("/api/profile", { method: "PUT", body: JSON.stringify(payload) }));
      setMessage("Profile saved. Reanalyze jobs to apply the changes.");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "Could not save profile.");
    } finally {
      setSaving(false);
    }
  }

  function updateResume<K extends keyof ResumeProfile>(key: K, value: ResumeProfile[K]) {
    setResumeProfile((current) => (current ? { ...current, [key]: value } : current));
  }

  function updateLanguageCredential<K extends keyof LanguageCredential>(
    index: number,
    key: K,
    value: LanguageCredential[K],
  ) {
    if (!resumeProfile) return;
    const credentials = (resumeProfile.language_credentials_json ?? []).map((item, itemIndex) =>
      itemIndex === index ? { ...item, [key]: value } : item,
    );
    updateResume("language_credentials_json", credentials);
  }

  function addLanguageCredential() {
    if (!resumeProfile) return;
    updateResume("language_credentials_json", [
      ...(resumeProfile.language_credentials_json ?? []),
      { language: "", proficiency: "", certificate: "", score: "", verified: false },
    ]);
  }

  function removeLanguageCredential(index: number) {
    if (!resumeProfile) return;
    updateResume(
      "language_credentials_json",
      (resumeProfile.language_credentials_json ?? []).filter((_, itemIndex) => itemIndex !== index),
    );
  }

  async function saveResumeProfile() {
    if (!resumeProfile) return;
    setSaving(true);
    const payload = Object.fromEntries(
      Object.entries(resumeProfile).filter(
        ([key]) => !["id", "user_id", "created_at", "updated_at"].includes(key),
      ),
    );
    try {
      setResumeProfile(await api<ResumeProfile>("/api/resume-profile", {
        method: "PUT",
        body: JSON.stringify(payload),
      }));
      await loadVerifiedSkills();
      setMessage("Resume Profile saved.");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "Could not save Resume Profile.");
    } finally {
      setSaving(false);
    }
  }

  async function attachTukiProject() {
    setAttachingTuki(true);
    try {
      const result = await api<{ added: boolean; project_name: string }>(
        "/api/resume-profile/projects/tuki",
        { method: "POST", body: JSON.stringify({}) },
      );
      const refreshed = await api<ResumeProfile>("/api/resume-profile");
      setResumeProfile(refreshed);
      await loadVerifiedSkills();
      setMessage(result.added ? `${result.project_name} added to your verified projects.` : "TUKI was already in your verified projects.");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "Could not add TUKI to Resume Profile.");
    } finally {
      setAttachingTuki(false);
    }
  }

  async function attachCutyProject() {
    setAttachingCuty(true);
    try {
      const result = await api<{ updated: boolean; project_name: string }>(
        "/api/resume-profile/projects/cuty",
        { method: "POST", body: JSON.stringify({}) },
      );
      const refreshed = await api<ResumeProfile>("/api/resume-profile");
      setResumeProfile(refreshed);
      await loadVerifiedSkills();
      setMessage(result.updated ? `${result.project_name} added to your verified projects.` : "C.U.T.Y. was already in your verified projects.");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "Could not add C.U.T.Y. to Resume Profile.");
    } finally {
      setAttachingCuty(false);
    }
  }

  async function sendTestEmail() {
    if (!profile) return;
    setTestingEmail(true);
    const payload = Object.fromEntries(
      Object.entries(profile).filter(([key]) => !["id", "updated_at"].includes(key)),
    );
    try {
      const saved = await api<Profile>("/api/profile", {
        method: "PUT",
        body: JSON.stringify(payload),
      });
      setProfile(saved);
      const result = await api<EmailActionResult>("/api/notifications/test-email", {
        method: "POST",
      });
      setMessage(`${result.message} Provider: ${result.provider}.`);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "Could not send the test email.");
    } finally {
      setTestingEmail(false);
    }
  }

  if (!profile) return <div className="empty-state">{message || "Loading profile…"}</div>;

  return (
    <>
      <header className="page-header">
        <div>
          <p className="eyebrow">Scoring input</p>
          <h1>Profile</h1>
          <p className="page-subtitle">The evidence used for fit, eligibility, and resume recommendations.</p>
        </div>
        <button className="button primary" onClick={saveProfile} disabled={saving}>
          <Save size={16} /> {saving ? "Saving" : "Save profile"}
        </button>
      </header>

      {message && <div className="notice" role="status">{message}</div>}

      <div className="profile-layout">
        <ApplicationProfileSection />
        {resumeProfile && (
          <section className="form-section resume-profile-section">
            <div className="form-section-title"><UserRound size={19} /><h2>Resume Profile</h2></div>
            <p className="section-description">Verified facts available to the tailored-resume generator. Leave unconfirmed information empty.</p>
            {isSantiagoResumeProfile(resumeProfile) && (
              <div className="verified-skills-panel">
                <h3>TUKI — Five-Finger Robotic Hand &amp; Digital Twin</h3>
                <p>Personal project evidence for resume tailoring. Technologies remain linked to this project and are not recorded as professional employment.</p>
                <a href="https://github.com/santi-bnt/T.U.K.I." target="_blank" rel="noreferrer">GitHub repository</a>
                <span> · </span>
                <a href="https://tuki-arm.vercel.app/" target="_blank" rel="noreferrer">Demo</a>
                <div className="header-actions">
                  <button type="button" className="button secondary" onClick={() => void attachTukiProject()} disabled={saving || attachingTuki || hasTukiProject(resumeProfile.projects_json)}>
                    <Plus size={16} /> {hasTukiProject(resumeProfile.projects_json) ? "TUKI is in your project profile" : attachingTuki ? "Adding TUKI…" : "Add TUKI to Resume Profile"}
                  </button>
                </div>
              </div>
            )}
            {isSantiagoResumeProfile(resumeProfile) && (
              <div className="verified-skills-panel">
                <h3>C.U.T.Y. — Companion Unit That Yaps</h3>
                <p>Team project evidence is linked to the project; the public repository does not assign subsystem ownership to individuals.</p>
                <a href="https://github.com/santi-bnt/C.U.T.Y" target="_blank" rel="noreferrer">GitHub repository</a>
                <span> · </span>
                <a href="https://cuty.mx" target="_blank" rel="noreferrer">Project site</a>
                <div className="header-actions">
                  <button type="button" className="button secondary" onClick={() => void attachCutyProject()} disabled={saving || attachingCuty || hasCutyProject(resumeProfile.projects_json)}>
                    <Plus size={16} /> {hasCutyProject(resumeProfile.projects_json) ? "C.U.T.Y. is in your project profile" : attachingCuty ? "Adding C.U.T.Y.…" : "Add C.U.T.Y. to Resume Profile"}
                  </button>
                </div>
              </div>
            )}
            <div className="verified-skills-panel">
              <h3>Verified Skills</h3>
              <p>Read-only canonical registry built from explicit profile, project, course, and experience evidence.</p>
              <div className="verified-skill-groups">
                {verifiedSkillGroups.map((group) => (
                  <div key={group.name}>
                    <strong>{group.name}</strong>
                    <div className="resume-chips">
                      {group.items.map((item) => (
                        <span key={item.skill} title={item.evidence.join("; ")}>{item.skill}</span>
                      ))}
                    </div>
                  </div>
                ))}
              </div>
            </div>
            <div className="form-grid two">
              <label>Resume name<input value={resumeProfile.full_name} onChange={(event) => updateResume("full_name", event.target.value)} /></label>
              <label>Email<input type="email" value={resumeProfile.email} onChange={(event) => updateResume("email", event.target.value)} /></label>
              <label>Phone<input value={resumeProfile.phone} onChange={(event) => updateResume("phone", event.target.value)} /></label>
              <label>Location<input value={resumeProfile.location} onChange={(event) => updateResume("location", event.target.value)} /></label>
              <label>LinkedIn URL<input value={resumeProfile.linkedin_url} onChange={(event) => updateResume("linkedin_url", event.target.value)} /></label>
              <label>GitHub URL<input value={resumeProfile.github_url} onChange={(event) => updateResume("github_url", event.target.value)} /></label>
              <label>Headline<input value={resumeProfile.headline} onChange={(event) => updateResume("headline", event.target.value)} /></label>
              <label>Languages<textarea rows={3} value={resumeProfile.languages_json.join("\n")} onChange={(event) => updateResume("languages_json", event.target.value.split("\n").map((value) => value.trim()).filter(Boolean))} /></label>
              <div className="language-credentials-editor">
                <div className="language-credentials-heading">
                  <div><strong>Language profile and credentials</strong><small>Language level plus optional official exam evidence used by every resume target.</small></div>
                  <button type="button" className="button secondary" onClick={addLanguageCredential}><Plus size={15} /> Add credential</button>
                </div>
                {(resumeProfile.language_credentials_json ?? []).map((credential, index) => (
                  <div className="language-credential-row" key={`${credential.language}-${index}`}>
                    <label>Language<input value={credential.language} onChange={(event) => updateLanguageCredential(index, "language", event.target.value)} /></label>
                    <label>Proficiency<input value={credential.proficiency} onChange={(event) => updateLanguageCredential(index, "proficiency", event.target.value)} /></label>
                    <label>Certificate<input value={credential.certificate} onChange={(event) => updateLanguageCredential(index, "certificate", event.target.value)} /></label>
                    <label>Score<input value={credential.score} onChange={(event) => updateLanguageCredential(index, "score", event.target.value)} /></label>
                    <label className="language-verified"><input type="checkbox" checked={credential.verified} onChange={(event) => updateLanguageCredential(index, "verified", event.target.checked)} /><BadgeCheck size={16} /> Verified fact</label>
                    <button type="button" className="icon-button" aria-label={`Remove ${credential.language || "language"} credential`} onClick={() => removeLanguageCredential(index)}><Trash2 size={16} /></button>
                  </div>
                ))}
              </div>
              <label>Verified summary<textarea rows={5} value={resumeProfile.summary} onChange={(event) => updateResume("summary", event.target.value)} /></label>
              <label>Explicit verified skill records<textarea rows={5} value={resumeProfile.skills_json.join(", ")} onChange={(event) => updateResume("skills_json", event.target.value.split(",").map((value) => value.trim()).filter(Boolean))} /></label>
              <label>Coursework<textarea rows={6} value={resumeProfile.coursework_json.map((value) => typeof value === "string" ? value : JSON.stringify(value)).join("\n")} onChange={(event) => updateResume("coursework_json", parseCourseworkLines(event.target.value))} /></label>
              <label>Forbidden or unconfirmed claims<textarea rows={4} value={resumeProfile.forbidden_claims_json.join("\n")} onChange={(event) => updateResume("forbidden_claims_json", event.target.value.split("\n").map((value) => value.trim()).filter(Boolean))} /></label>
            </div>
            <button className="button secondary" onClick={() => void saveResumeProfile()} disabled={saving}><Save size={16} /> Save Resume Profile</button>
          </section>
        )}
        <section className="form-section">
          <div className="form-section-title"><UserRound size={19} /><h2>Candidate</h2></div>
          {profile.profile_warnings.length > 0 && (
            <div className="warning-banner" role="alert">
              <strong>Profile information needs confirmation</strong>
              {profile.profile_warnings.map((warning) => <p key={warning}>{warning}</p>)}
            </div>
          )}
          <div className="form-grid two">
            <label>Full name<input value={profile.full_name} onChange={(e) => update("full_name", e.target.value)} /></label>
            <label>Workspace display name<input value={profile.display_name} onChange={(e) => update("display_name", e.target.value)} /></label>
            <label>Nationality<input value={profile.nationality} onChange={(e) => update("nationality", e.target.value)} /></label>
            <label>Citizenship country<input value={profile.citizenship_country} onChange={(e) => update("citizenship_country", e.target.value)} /></label>
            <label>Official degree/program name<input value={profile.official_degree_name ?? profile.degree} onChange={(e) => { update("official_degree_name", e.target.value || null); update("degree", e.target.value); }} /></label>
            <label>Current semester<input type="number" value={profile.current_semester ?? ""} onChange={(e) => update("current_semester", e.target.value ? Number(e.target.value) : null)} /></label>
            <label>University<input value={profile.university} onChange={(e) => update("university", e.target.value)} /></label>
            <label>Graduation year<input type="number" value={profile.graduation_year} onChange={(e) => update("graduation_year", Number(e.target.value))} /></label>
            <label>Graduation date<input type="date" value={profile.graduation_date ?? ""} onChange={(e) => update("graduation_date", e.target.value || null)} /></label>
            <label>
              Current degree level
              <select value={profile.degree_level_current} onChange={(e) => update("degree_level_current", e.target.value as Profile["degree_level_current"])}>
                <option value="BACHELORS">Bachelor&apos;s</option>
                <option value="MASTERS">Master&apos;s</option>
                <option value="PHD">PhD / Doctorate</option>
                <option value="UNKNOWN">Unknown</option>
              </select>
            </label>
            <label>
              Degree status
              <select value={profile.degree_status} onChange={(e) => update("degree_status", e.target.value as Profile["degree_status"])}>
                <option value="IN_PROGRESS">In progress</option>
                <option value="COMPLETED">Completed</option>
                <option value="EXPECTED_BEFORE_START">Expected before job start</option>
                <option value="UNKNOWN">Unknown</option>
              </select>
            </label>
            <label>Expected graduation date<input type="date" value={profile.expected_graduation_date ?? ""} onChange={(e) => update("expected_graduation_date", e.target.value || null)} /></label>
            <label>Canonical degree field<input value={profile.degree_field} onChange={(e) => update("degree_field", e.target.value)} /></label>
            <label>GPA<input type="number" step="0.01" value={profile.gpa} onChange={(e) => update("gpa", Number(e.target.value))} /></label>
            <label>GPA scale<input type="number" value={profile.gpa_scale ?? ""} onChange={(e) => update("gpa_scale", e.target.value ? Number(e.target.value) : null)} /></label>
          </div>
          <label className="checkbox-row">
            <input type="checkbox" checked={profile.willing_to_relocate} onChange={(e) => update("willing_to_relocate", e.target.checked)} />
            Willing to relocate
          </label>
        </section>

        <section className="form-section">
          <h2>Skills and target roles</h2>
          <div className="form-grid two">
            <label>
              Skills
              <textarea rows={8} value={profile.skills.join(", ")} onChange={(e) => update("skills", e.target.value.split(",").map((value) => value.trim()).filter(Boolean))} />
            </label>
            <label>
              Preferred roles
              <textarea rows={8} value={profile.preferred_roles.join("\n")} onChange={(e) => update("preferred_roles", e.target.value.split("\n").map((value) => value.trim()).filter(Boolean))} />
            </label>
          </div>
        </section>

        <section className="form-section">
          <h2>Special program eligibility</h2>
          <p className="status-reason">
            These explicit values are used only when a posting restricts participation to a special group. Internship Radar never infers protected status from other profile data.
          </p>
          <div className="form-grid two">
            <label>
              Veteran status
              <select value={profile.veteran_status} onChange={(event) => update("veteran_status", event.target.value as Profile["veteran_status"])}>
                <option value="NOT_VETERAN">Not a veteran</option>
                <option value="VETERAN">Veteran</option>
                <option value="UNKNOWN">Prefer not to specify / unknown</option>
              </select>
            </label>
            <label>
              Military status
              <select value={profile.military_status} onChange={(event) => update("military_status", event.target.value as Profile["military_status"])}>
                <option value="NONE">None</option>
                <option value="ACTIVE_DUTY">Active duty</option>
                <option value="TRANSITIONING_SERVICE_MEMBER">Transitioning service member</option>
                <option value="VETERAN">Veteran</option>
                <option value="UNKNOWN">Prefer not to specify / unknown</option>
              </select>
            </label>
            <label>
              Disability status
              <select value={profile.disability_status} onChange={(event) => update("disability_status", event.target.value as Profile["disability_status"])}>
                <option value="NO_DISABILITY">No disability</option>
                <option value="HAS_DISABILITY">Person with a disability</option>
                <option value="UNKNOWN">Prefer not to specify / unknown</option>
              </select>
            </label>
          </div>
          <label className="checkbox-row">
            <input type="checkbox" checked={profile.military_spouse} onChange={(event) => update("military_spouse", event.target.checked)} />
            Military spouse
          </label>
          <label className="checkbox-row">
            <input type="checkbox" checked={profile.current_service_member} onChange={(event) => update("current_service_member", event.target.checked)} />
            Current service member
          </label>
        </section>

        <section className="form-section">
          <h2>Location and authorization</h2>
          <div className="form-grid two">
            <label>
              Preferred locations
              <textarea rows={5} value={profile.preferred_locations.join("\n")} onChange={(e) => update("preferred_locations", e.target.value.split("\n").map((value) => value.trim()).filter(Boolean))} />
            </label>
            <label>
              Work authorization
              <textarea rows={5} value={Object.entries(profile.work_authorizations).map(([key, value]) => `${key}: ${value}`).join("\n")} onChange={(e) => update("work_authorizations", linesToMap(e.target.value))} />
            </label>
            <label>
              Countries where currently authorized to work
              <textarea rows={3} value={profile.work_authorized_countries.join("\n")} onChange={(e) => update("work_authorized_countries", e.target.value.split("\n").map((value) => value.trim()).filter(Boolean))} />
            </label>
            <label>
              Visas
              <textarea rows={3} value={profile.visas.join("\n")} onChange={(e) => update("visas", e.target.value.split("\n").map((value) => value.trim()).filter(Boolean))} />
            </label>
            <label>
              Education notes
              <textarea rows={3} value={profile.education_notes} onChange={(e) => update("education_notes", e.target.value)} />
            </label>
          </div>
          <label className="checkbox-row">
            <input type="checkbox" checked={profile.us_work_authorized} onChange={(e) => update("us_work_authorized", e.target.checked)} />
            Currently authorized to work in the United States
          </label>
          <label className="checkbox-row">
            <input type="checkbox" checked={profile.requires_us_employment_sponsorship} onChange={(e) => update("requires_us_employment_sponsorship", e.target.checked)} />
            Requires U.S. employment sponsorship now or in the future
          </label>
        </section>

        <section className="form-section">
          <h2>Search settings</h2>
          <div className="settings-grid">
            <fieldset className="settings-group">
              <legend>Countries to search</legend>
              {["Mexico", "United States", "Canada"].map((country) => (
                <label className="checkbox-row" key={country}>
                  <input
                    type="checkbox"
                    checked={profile.countries_to_search.includes(country)}
                    onChange={() => update(
                      "countries_to_search",
                      profile.countries_to_search.includes(country)
                        ? profile.countries_to_search.filter((item) => item !== country)
                        : [...profile.countries_to_search, country],
                    )}
                  />
                  {country}
                </label>
              ))}
            </fieldset>
            <fieldset className="settings-group">
              <legend>Remote preferences</legend>
              {[
                ["include_remote", "Include remote jobs"],
                ["only_remote", "Only remote jobs"],
                ["remote_from_mexico_only", "Only remote jobs confirmed from Mexico"],
                ["include_hybrid", "Include hybrid jobs"],
                ["include_onsite", "Include on-site jobs"],
              ].map(([key, label]) => (
                <label className="checkbox-row" key={key}>
                  <input
                    type="checkbox"
                    checked={Boolean(profile[key as keyof Profile])}
                    onChange={(event) => update(key as keyof Profile, event.target.checked as never)}
                  />
                  {label}
                </label>
              ))}
            </fieldset>
            <fieldset className="settings-group">
              <legend>Priority alerts</legend>
              {[
                ["priority_alerts", "Enable priority alerts"],
                ["alert_for_major_companies", "Alert for major companies"],
                ["alert_for_deadlines", "Alert for deadlines"],
                ["immediate_priority_alerts", "Immediate priority alerts"],
              ].map(([key, label]) => (
                <label className="checkbox-row" key={key}>
                  <input
                    type="checkbox"
                    checked={Boolean(profile[key as keyof Profile])}
                    onChange={(event) => update(key as keyof Profile, event.target.checked as never)}
                  />
                  {label}
                </label>
              ))}
              <div className="threshold-row">
                <label>
                  Minimum score
                  <input type="number" min="0" max="100" value={profile.priority_minimum_score} onChange={(event) => update("priority_minimum_score", Number(event.target.value))} />
                </label>
                <label>
                  Major company score
                  <input type="number" min="0" max="100" value={profile.major_company_minimum_score} onChange={(event) => update("major_company_minimum_score", Number(event.target.value))} />
                </label>
              </div>
            </fieldset>
          </div>
        </section>

        <section className="form-section">
          <div className="form-section-title"><Mail size={19} /><h2>Email notifications</h2></div>
          <div className="email-settings-layout">
            <div className="email-preferences">
              {[
                ["email_notifications", "Enable email notifications"],
                ["priority_email_alerts", "Priority alerts"],
                ["major_company_email_alerts", "Major company alerts"],
                ["deadline_alerts", "Deadline alerts"],
                ["daily_digest", "Daily digest"],
                ["application_follow_up_alerts", "Application follow-up reminders"],
              ].map(([key, label]) => (
                <label className="checkbox-row" key={key}>
                  <input
                    type="checkbox"
                    checked={Boolean(profile[key as keyof Profile])}
                    onChange={(event) => update(key as keyof Profile, event.target.checked as never)}
                  />
                  {label}
                </label>
              ))}
            </div>
            <div className="email-fields">
              <label>
                Recipient email
                <input
                  type="email"
                  value={profile.notification_email}
                  onChange={(event) => update("notification_email", event.target.value)}
                />
              </label>
              <label>
                Minimum score for email alert
                <input
                  type="number"
                  min="0"
                  max="100"
                  value={profile.email_minimum_score}
                  onChange={(event) => update("email_minimum_score", Number(event.target.value))}
                />
              </label>
              <div className="email-test-action">
                <button
                  className="button secondary"
                  onClick={() => void sendTestEmail()}
                  disabled={testingEmail}
                >
                  <Send size={16} /> {testingEmail ? "Sending" : "Send test email"}
                </button>
              </div>
            </div>
          </div>
        </section>

        <section className="form-section">
          <h2>Projects</h2>
          <div className="project-list">
            {profile.projects.map((project, index) => (
              <div className="project-row" key={`${project.name}-${index}`}>
                <input
                  aria-label={`Project ${index + 1} name`}
                  value={project.name}
                  onChange={(e) => update("projects", profile.projects.map((item, itemIndex) => itemIndex === index ? { ...item, name: e.target.value } : item))}
                />
                <textarea
                  rows={2}
                  aria-label={`Project ${index + 1} details`}
                  value={project.details}
                  onChange={(e) => update("projects", profile.projects.map((item, itemIndex) => itemIndex === index ? { ...item, details: e.target.value } : item))}
                />
              </div>
            ))}
          </div>
        </section>
      </div>
    </>
  );
}

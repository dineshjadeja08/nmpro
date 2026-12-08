"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  CheckCircle2,
  Clock3,
  Eye,
  FileCheck2,
  MapPin,
  RefreshCw,
  Search,
  ShieldCheck,
  X,
} from "lucide-react";
import { api, base } from "../lib/api";
import { AdminErrorState } from "./admin/admin-error-state";
import { AdminStatusBadge } from "./admin/admin-status-badge";

type Document = { id: string; kind: string; status: string };
type Skill = { id: string; code: string; is_verified: boolean };
type Area = { id: string; name: string; postal_code?: string };
type Application = {
  id: string;
  display_name: string;
  phone_e164: string;
  city: string;
  verification_status: string;
  experience_years?: number;
  review_note?: string;
  documents: Document[];
  skills: Skill[];
  zones: Area[];
  requested_zone_ids: string[];
};
type Zone = Area & { city: string };
type Filter = "UNDER_REVIEW" | "PENDING_DOCUMENTS" | "VERIFIED" | "REJECTED";

const filters: { value: Filter; label: string }[] = [
  { value: "UNDER_REVIEW", label: "Needs review" },
  { value: "PENDING_DOCUMENTS", label: "Waiting for documents" },
  { value: "VERIFIED", label: "Approved" },
  { value: "REJECTED", label: "Rejected" },
];
const identityKinds = new Set([
  "IDENTITY",
  "AADHAAR_FRONT",
  "AADHAAR_BACK",
  "PAN",
]);
const pretty = (value: string) =>
  value.replaceAll("_", " ").replace(/\b\w/g, (letter) => letter.toUpperCase());

export default function Verification() {
  const [filter, setFilter] = useState<Filter>("UNDER_REVIEW");
  const [rows, setRows] = useState<Application[]>([]);
  const [selected, setSelected] = useState<Application | null>(null);
  const [zones, setZones] = useState<Zone[]>([]);
  const [search, setSearch] = useState("");
  const [zoneToAdd, setZoneToAdd] = useState("");
  const [note, setNote] = useState("");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [preview, setPreview] = useState<{
    url: string;
    type: string;
    name: string;
  } | null>(null);
  const loadSequence = useRef(0);

  const load = useCallback(async () => {
    const sequence = ++loadSequence.current;
    setLoading(true);
    setError("");
    try {
      const [applications, zoneData] = await Promise.all([
        api<{ applications: Application[] }>(
          `/technicians/admin/applications/?status=${filter}`,
        ),
        api<{ zones: Zone[] }>("/technicians/zones/"),
      ]);
      if (sequence !== loadSequence.current) return;
      setRows(applications.applications);
      setZones(zoneData.zones);
      setSelected(
        (current) =>
          applications.applications.find((row) => row.id === current?.id) ??
          applications.applications[0] ??
          null,
      );
    } catch (caught) {
      if (sequence === loadSequence.current)
        setError(
          caught instanceof Error
            ? caught.message
            : "Could not load applications.",
        );
    } finally {
      if (sequence === loadSequence.current) setLoading(false);
    }
  }, [filter]);

  useEffect(() => {
    void load();
  }, [load]);
  useEffect(() => {
    if (!preview) return;
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") setPreview(null);
    };
    window.addEventListener("keydown", closeOnEscape);
    return () => {
      window.removeEventListener("keydown", closeOnEscape);
      URL.revokeObjectURL(preview.url);
    };
  }, [preview]);

  const visibleRows = useMemo(() => {
    const query = search.trim().toLowerCase();
    return query
      ? rows.filter((row) =>
          `${row.display_name} ${row.phone_e164} ${row.city}`
            .toLowerCase()
            .includes(query),
        )
      : rows;
  }, [rows, search]);
  const approvedIdentity =
    selected?.documents.some(
      (document) =>
        identityKinds.has(document.kind) && document.status === "APPROVED",
    ) ?? false;
  const verifiedSkill =
    selected?.skills.some((skill) => skill.is_verified) ?? false;
  const assignedArea = Boolean(selected?.zones.length);
  const canApprove =
    ["UNDER_REVIEW", "PENDING_DOCUMENTS"].includes(selected?.verification_status ?? "") &&
    approvedIdentity &&
    verifiedSkill &&
    assignedArea;
  const unassignedZones = zones.filter(
    (zone) => !selected?.zones.some((assigned) => assigned.id === zone.id),
  );

  const runAction = async (action: () => Promise<unknown>, success: string) => {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await action();
      setSearch("");
      setNote("");
      await load();
      setNotice(success);
      setZoneToAdd("");
    } catch (caught) {
      setError(
        caught instanceof Error
          ? caught.message
          : "The action could not be completed.",
      );
    } finally {
      setBusy(false);
    }
  };

  const openDocument = async (document: Document) => {
    setBusy(true);
    setError("");
    try {
      const response = await fetch(
        `${base}/api/v1/technicians/admin/documents/${document.id}/`,
        { credentials: "include", cache: "no-store" },
      );
      if (!response.ok)
        throw new Error("Could not open this document. Please retry.");
      const blob = await response.blob();
      setPreview({
        url: URL.createObjectURL(blob),
        type: blob.type,
        name: pretty(document.kind),
      });
    } catch (caught) {
      setError(
        caught instanceof Error
          ? caught.message
          : "Could not open this document.",
      );
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-teal-100 bg-teal-50 px-4 py-3 text-sm text-teal-950">
        <div className="flex items-start gap-3">
          <ShieldCheck className="mt-0.5 h-5 w-5 shrink-0 text-teal-700" />
          <p>
            <strong>Review in three steps:</strong> approve an identity
            document, verify a skill, and assign a service area. Then approve
            the partner.
          </p>
        </div>
        <button
          type="button"
          onClick={() => void load()}
          disabled={loading || busy}
          className="inline-flex items-center gap-1.5 rounded-lg border border-teal-200 bg-white px-3 py-2 text-xs font-bold text-teal-800 hover:bg-teal-100 disabled:opacity-50"
        >
          <RefreshCw className={`h-4 w-4 ${loading ? "animate-spin" : ""}`} />{" "}
          Refresh
        </button>
      </div>
      {notice && (
        <div
          role="status"
          className="rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm font-medium text-emerald-900"
        >
          {notice}
        </div>
      )}
      {error && <AdminErrorState message={error} onRetry={() => void load()} />}

      <div className="grid gap-5 xl:grid-cols-[340px_minmax(0,1fr)]">
        <section
          className="min-w-0 overflow-hidden rounded-xl border border-slate-200 bg-white shadow-sm"
          aria-label="Partner applications"
        >
          <div className="border-b border-slate-200 p-4">
            <h2 className="text-base font-bold text-slate-950">Applications</h2>
            <p className="mt-0.5 text-xs text-slate-500">
              {loading
                ? "Loading…"
                : `${rows.length} in ${filters.find((item) => item.value === filter)?.label.toLowerCase()}`}
            </p>
            <div
              className="mt-4 flex flex-wrap gap-1.5"
              aria-label="Filter applications"
            >
              {filters.map((item) => (
                <button
                  key={item.value}
                  type="button"
                  aria-pressed={filter === item.value}
                  onClick={() => {
                    setFilter(item.value);
                    setSelected(null);
                    setSearch("");
                    setNote("");
                    setZoneToAdd("");
                    setNotice("");
                  }}
                  className={`rounded-lg px-2.5 py-1.5 text-xs font-bold transition ${filter === item.value ? "bg-teal-700 text-white" : "bg-slate-100 text-slate-600 hover:bg-slate-200"}`}
                >
                  {item.label}
                </button>
              ))}
            </div>
            <label className="mt-4 flex items-center gap-2 rounded-lg border border-slate-200 bg-slate-50 px-3 focus-within:border-teal-500">
              <Search className="h-4 w-4 text-slate-400" />
              <input
                value={search}
                onChange={(event) => {
                  const query = event.target.value;
                  setSearch(query);
                  const matches = rows.filter((row) =>
                    `${row.display_name} ${row.phone_e164} ${row.city}`
                      .toLowerCase()
                      .includes(query.trim().toLowerCase()),
                  );
                  setSelected(matches[0] ?? null);
                  setNote("");
                }}
                placeholder="Search name, phone or city"
                aria-label="Search applications"
                className="h-10 min-w-0 flex-1 bg-transparent text-sm outline-none placeholder:text-slate-400"
              />
            </label>
          </div>
          <div className="max-h-[70vh] overflow-y-auto p-2">
            {loading ? (
              <p className="px-3 py-8 text-center text-sm text-slate-500">
                Loading applications…
              </p>
            ) : visibleRows.length === 0 ? (
              <div className="px-4 py-10 text-center">
                <FileCheck2 className="mx-auto h-8 w-8 text-slate-300" />
                <p className="mt-3 text-sm font-semibold text-slate-800">
                  {search ? "No matching partners" : "No applications here"}
                </p>
                <p className="mt-1 text-xs text-slate-500">
                  {search
                    ? "Try another name or phone number."
                    : "New applications appear after partners submit documents."}
                </p>
              </div>
            ) : (
              visibleRows.map((row) => (
                <button
                  key={row.id}
                  type="button"
                  onClick={() => {
                    setSelected(row);
                    setNote("");
                    setZoneToAdd("");
                    setError("");
                  }}
                  className={`mb-1 w-full rounded-lg border px-3 py-3 text-left transition ${selected?.id === row.id ? "border-teal-300 bg-teal-50 shadow-sm" : "border-transparent hover:border-slate-200 hover:bg-slate-50"}`}
                >
                  <span className="flex items-start justify-between gap-2">
                    <strong className="truncate text-sm text-slate-950">
                      {row.display_name}
                    </strong>
                    <AdminStatusBadge status={row.verification_status} />
                  </span>
                  <span className="mt-1 block text-xs text-slate-600">
                    {row.phone_e164} · {row.city || "City not provided"}
                  </span>
                  <span className="mt-2 block text-[11px] text-slate-500">
                    {row.documents.length} documents · {row.skills.length}{" "}
                    skills · {row.zones.length} areas
                  </span>
                </button>
              ))
            )}
          </div>
        </section>

        <section
          className="min-w-0 space-y-4"
          aria-label="Partner review details"
        >
          {!selected ? (
            <div className="rounded-xl border border-dashed border-slate-300 bg-white px-6 py-16 text-center shadow-sm">
              <ShieldCheck className="mx-auto h-10 w-10 text-teal-300" />
              <h2 className="mt-4 text-base font-bold text-slate-950">
                Select an application
              </h2>
              <p className="mt-1 text-sm text-slate-600">
                Choose a partner to review their documents and service areas.
              </p>
            </div>
          ) : (
            <>
              <div className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div>
                    <h2 className="text-xl font-bold text-slate-950">
                      {selected.display_name}
                    </h2>
                    <p className="mt-1 text-sm text-slate-600">
                      {selected.phone_e164} ·{" "}
                      {selected.city || "City not provided"}
                      {selected.experience_years
                        ? ` · ${selected.experience_years} years experience`
                        : ""}
                    </p>
                  </div>
                  <AdminStatusBadge status={selected.verification_status} />
                </div>
                <div className="mt-5 grid gap-2 sm:grid-cols-3">
                  {[
                    { label: "Identity document", done: approvedIdentity },
                    { label: "Verified skill", done: verifiedSkill },
                    { label: "Service area", done: assignedArea },
                  ].map((step) => (
                    <div
                      key={step.label}
                      className={`flex items-center gap-2 rounded-lg px-3 py-2 text-xs font-bold ${step.done ? "bg-emerald-50 text-emerald-800" : "bg-amber-50 text-amber-900"}`}
                    >
                      {step.done ? (
                        <CheckCircle2 className="h-4 w-4 shrink-0" />
                      ) : (
                        <Clock3 className="h-4 w-4 shrink-0" />
                      )}
                      {step.label}
                    </div>
                  ))}
                </div>
              </div>

              <div className="rounded-xl border border-slate-200 bg-white shadow-sm">
                <div className="border-b border-slate-200 px-5 py-4">
                  <h3 className="flex items-center gap-2 text-sm font-bold text-slate-950">
                    <FileCheck2 className="h-4 w-4 text-teal-700" /> 1. Review
                    documents
                  </h3>
                  <p className="mt-1 text-xs text-slate-500">
                    Open each file before approving it. At least one identity
                    document must be approved.
                  </p>
                </div>
                <div className="divide-y divide-slate-100">
                  {selected.documents.length === 0 ? (
                    <p className="px-5 py-5 text-sm text-slate-500">
                      No documents uploaded yet.
                    </p>
                  ) : (
                    selected.documents.map((document) => (
                      <div
                        key={document.id}
                        className="flex flex-wrap items-center justify-between gap-3 px-5 py-3"
                      >
                        <div>
                          <p className="text-sm font-semibold text-slate-900">
                            {pretty(document.kind)}
                          </p>
                          <AdminStatusBadge status={document.status} />
                        </div>
                        <div className="flex flex-wrap gap-2">
                          <button
                            type="button"
                            onClick={() => void openDocument(document)}
                            disabled={busy}
                            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 px-3 py-2 text-xs font-bold text-slate-700 hover:bg-slate-50 disabled:opacity-50"
                          >
                            <Eye className="h-4 w-4" /> View
                          </button>
                          {selected.verification_status === "UNDER_REVIEW" && (
                            <>
                              {document.status !== "APPROVED" && (
                                <button
                                  type="button"
                                  disabled={busy}
                                  onClick={() =>
                                    void runAction(
                                      () =>
                                        api(
                                          `/technicians/admin/documents/${document.id}/review/`,
                                          "POST",
                                          { status: "APPROVED" },
                                        ),
                                      "Document approved.",
                                    )
                                  }
                                  className="rounded-lg bg-teal-700 px-3 py-2 text-xs font-bold text-white hover:bg-teal-800 disabled:opacity-50"
                                >
                                  Approve
                                </button>
                              )}
                              {document.status !== "REJECTED" && (
                                <button
                                  type="button"
                                  disabled={busy}
                                  onClick={() =>
                                    void runAction(
                                      () =>
                                        api(
                                          `/technicians/admin/documents/${document.id}/review/`,
                                          "POST",
                                          { status: "REJECTED" },
                                        ),
                                      "Document rejected.",
                                    )
                                  }
                                  className="rounded-lg border border-red-200 px-3 py-2 text-xs font-bold text-red-700 hover:bg-red-50 disabled:opacity-50"
                                >
                                  Reject
                                </button>
                              )}
                            </>
                          )}
                        </div>
                      </div>
                    ))
                  )}
                </div>
              </div>

              <div className="rounded-xl border border-slate-200 bg-white shadow-sm">
                <div className="border-b border-slate-200 px-5 py-4">
                  <h3 className="flex items-center gap-2 text-sm font-bold text-slate-950">
                    <ShieldCheck className="h-4 w-4 text-teal-700" /> 2. Verify
                    skills
                  </h3>
                </div>
                <div className="divide-y divide-slate-100">
                  {selected.skills.length === 0 ? (
                    <p className="px-5 py-5 text-sm text-slate-500">
                      No skills submitted yet.
                    </p>
                  ) : (
                    selected.skills.map((skill) => (
                      <div
                        key={skill.id}
                        className="flex items-center justify-between gap-3 px-5 py-3"
                      >
                        <span className="text-sm font-semibold text-slate-900">
                          {pretty(skill.code)}
                        </span>
                        {skill.is_verified ? (
                          <span className="inline-flex items-center gap-1 text-xs font-bold text-emerald-700">
                            <CheckCircle2 className="h-4 w-4" /> Verified
                          </span>
                        ) : (
                          <button
                            type="button"
                            disabled={
                              busy ||
                              selected.verification_status !== "UNDER_REVIEW"
                            }
                            onClick={() =>
                              void runAction(
                                () =>
                                  api(
                                    `/technicians/admin/skills/${skill.id}/verify/`,
                                    "POST",
                                  ),
                                "Skill verified.",
                              )
                            }
                            className="rounded-lg bg-teal-700 px-3 py-2 text-xs font-bold text-white hover:bg-teal-800 disabled:opacity-50"
                          >
                            Verify skill
                          </button>
                        )}
                      </div>
                    ))
                  )}
                </div>
              </div>

              <div className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
                <h3 className="flex items-center gap-2 text-sm font-bold text-slate-950">
                  <MapPin className="h-4 w-4 text-teal-700" /> 3. Assign service
                  areas
                </h3>
                <p className="mt-1 text-xs text-slate-500">
                  Partners receive offers only in their assigned areas.
                </p>
                <div className="mt-3 flex flex-wrap gap-2">
                  {selected.zones.length ? (
                    selected.zones.map((zone) => (
                      <span
                        key={zone.id}
                        className="rounded-lg bg-emerald-50 px-2.5 py-1.5 text-xs font-semibold text-emerald-800"
                      >
                        {zone.name}
                        {zone.postal_code ? ` · ${zone.postal_code}` : ""}
                      </span>
                    ))
                  ) : (
                    <span className="text-sm text-slate-500">
                      No areas assigned.
                    </span>
                  )}
                </div>
                {selected.verification_status === "UNDER_REVIEW" && (
                  <div className="mt-4 flex flex-wrap gap-2">
                    <select
                      value={zoneToAdd}
                      onChange={(event) => setZoneToAdd(event.target.value)}
                      aria-label="Choose a service area"
                      className="min-h-10 min-w-[220px] flex-1 rounded-lg border border-slate-300 bg-white px-3 text-sm text-slate-900"
                    >
                      <option value="">Choose an area to assign</option>
                      {unassignedZones.map((zone) => (
                        <option key={zone.id} value={zone.id}>
                          {zone.name} · {zone.postal_code || zone.city}
                          {selected.requested_zone_ids.includes(zone.id)
                            ? " (requested)"
                            : ""}
                        </option>
                      ))}
                    </select>
                    <button
                      type="button"
                      disabled={!zoneToAdd || busy}
                      onClick={() =>
                        void runAction(
                          () =>
                            api(
                              `/technicians/admin/applications/${selected.id}/zones/`,
                              "POST",
                              { zone_id: zoneToAdd },
                            ),
                          "Service area assigned.",
                        )
                      }
                      className="rounded-lg bg-teal-700 px-4 py-2 text-xs font-bold text-white hover:bg-teal-800 disabled:opacity-50"
                    >
                      Assign area
                    </button>
                  </div>
                )}
              </div>

              {["UNDER_REVIEW", "PENDING_DOCUMENTS"].includes(selected.verification_status) && (
                <div className="rounded-xl border border-teal-200 bg-white p-5 shadow-sm">
                  <h3 className="text-sm font-bold text-slate-950">
                    Final decision
                  </h3>
                  <p className="mt-1 text-xs text-slate-600">
                    Approval lets the partner pay the joining fee. App access is
                    enabled separately after payment.
                  </p>
                  {!canApprove && (
                    <p className="mt-3 rounded-lg bg-amber-50 px-3 py-2 text-xs font-medium text-amber-900">
                      Complete the three review steps above to enable approval.
                    </p>
                  )}
                  <label className="mt-4 block text-xs font-bold text-slate-700">
                    Review note{" "}
                    <span className="font-normal text-slate-500">
                      (required when rejecting)
                    </span>
                    <textarea
                      value={note}
                      onChange={(event) => setNote(event.target.value)}
                      rows={2}
                      maxLength={240}
                      placeholder="Add a clear reason if rejecting"
                      className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm font-normal text-slate-900 outline-none focus:border-teal-500"
                    />
                  </label>
                  <div className="mt-4 flex flex-wrap gap-2">
                    <button
                      type="button"
                      disabled={!canApprove || busy}
                      onClick={() =>
                        void runAction(
                          () =>
                            api(
                              `/technicians/admin/applications/${selected.id}/review/`,
                              "POST",
                              { status: "VERIFIED", note: note.trim() },
                            ),
                          "Partner approved. They can now pay the joining fee.",
                        )
                      }
                      className="inline-flex items-center gap-2 rounded-lg bg-teal-700 px-4 py-2.5 text-sm font-bold text-white hover:bg-teal-800 disabled:opacity-50"
                    >
                      <CheckCircle2 className="h-4 w-4" /> Approve partner
                    </button>
                    <button
                      type="button"
                      disabled={!note.trim() || busy}
                      onClick={() => {
                        if (
                          window.confirm(
                            `Reject ${selected.display_name}'s application?`,
                          )
                        )
                          void runAction(
                            () =>
                              api(
                                `/technicians/admin/applications/${selected.id}/review/`,
                                "POST",
                                { status: "REJECTED", note: note.trim() },
                              ),
                            "Application rejected. The partner can correct and resubmit it.",
                          );
                      }}
                      className="rounded-lg border border-red-200 px-4 py-2.5 text-sm font-bold text-red-700 hover:bg-red-50 disabled:opacity-50"
                    >
                      Reject application
                    </button>
                  </div>
                </div>
              )}
              {selected.verification_status === "REJECTED" &&
                selected.review_note && (
                  <div className="rounded-xl border border-red-200 bg-red-50 p-4 text-sm text-red-900">
                    <strong>Rejection reason:</strong> {selected.review_note}
                  </div>
                )}
              {selected.verification_status === "VERIFIED" && (
                <div className="rounded-xl border border-emerald-200 bg-emerald-50 p-4 text-sm text-emerald-900">
                  <strong>Partner approved.</strong> Joining fee and app access
                  are managed in the technician profile.{" "}
                  <a
                    href={`/technicians/${selected.id}`}
                    className="font-bold underline underline-offset-2"
                  >
                    Open partner profile
                  </a>
                </div>
              )}
            </>
          )}
        </section>
      </div>

      {preview && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label={`${preview.name} preview`}
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/75 p-4"
        >
          <div className="flex h-[min(90vh,800px)] w-full max-w-4xl flex-col overflow-hidden rounded-xl bg-white shadow-2xl">
            <div className="flex items-center justify-between gap-3 border-b border-slate-200 px-4 py-3">
              <strong className="text-sm text-slate-950">{preview.name}</strong>
              <div className="flex items-center gap-2">
                <a
                  href={preview.url}
                  download={preview.name}
                  className="rounded-lg border border-slate-300 px-3 py-1.5 text-xs font-bold text-slate-700"
                >
                  Download
                </a>
                <button
                  type="button"
                  onClick={() => setPreview(null)}
                  aria-label="Close preview"
                  autoFocus
                  className="rounded-lg p-2 text-slate-600 hover:bg-slate-100"
                >
                  <X className="h-5 w-5" />
                </button>
              </div>
            </div>
            {preview.type.startsWith("image/") ? (
              <img
                src={preview.url}
                alt={preview.name}
                className="min-h-0 flex-1 object-contain p-3"
              />
            ) : (
              <iframe
                src={preview.url}
                title={preview.name}
                className="min-h-0 flex-1"
              />
            )}
          </div>
        </div>
      )}
    </div>
  );
}

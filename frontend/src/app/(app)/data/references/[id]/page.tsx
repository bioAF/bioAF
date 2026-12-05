"use client";

import { NOT_SET } from "@/lib/placeholders";
import { useToast } from "@/components/shared/Toast";
import { Modal } from "@/components/shared/Modal";
import { useCallback, useEffect, useState } from "react";
import { useRouter, useParams } from "next/navigation";
import { ReferenceStatusBadge } from "@/components/references/ReferenceStatusBadge";
import { LoadingSpinner } from "@/components/shared/LoadingSpinner";
import { usePermissions } from "@/hooks/usePermissions";
import { useResource } from "@/hooks/useResource";
import { api } from "@/lib/api";
import { finalizeReferenceImport } from "@/lib/references";
import { clickableRow } from "@/lib/a11y";
import { logError, loadFailureMessage } from "@/lib/errorReporting";
import { ErrorState } from "@/components/shared/ErrorState";
import { Card } from "@/components/ui/Card";
import { Button } from "@/components/ui/Button";

import type {
  ReferenceDatasetDetail,
  ReferenceDataset,
  ReferenceDatasetListResponse,
  ReferenceImportStatusResponse,
  ImpactSummary,
} from "@/lib/types";
import { formatBytes } from "@/lib/bytes";
import { TabList, TabPanel, useTabIds } from "@/components/ui/Tabs";
import { formatRecordedTime } from "@/lib/recordedTime";

const IMPORT_POLL_INTERVAL_MS = 5000;

function isNotFound(error: unknown): boolean {
  return (error as { status?: unknown } | null)?.status === 404;
}

type Tab = "files" | "impact" | "details" | "versions";

function isTerminalImport(status: string): boolean {
  return status === "active" || status === "failed";
}

export default function DataReferenceDetailPage() {
  const router = useRouter();
  const params = useParams();
  const id = params.id as string;
  const { canAccess } = usePermissions();
  const canUpload = canAccess("references", "upload");
  const canDeprecate = canAccess("pipelines", "create");
  const canApproveDeprecation = canAccess("infrastructure", "configure");

  const toast = useToast();
  const [reference, setReference] = useState<ReferenceDatasetDetail | null>(null);
  const [loading, setLoading] = useState(true);
  // Always opens on Files: unlike experiments there is no ?tab= deep link.
  const [activeTab, setActiveTab] = useState<Tab>("files");
  const tabIds = useTabIds();

  const [impactFailed, setImpactFailed] = useState(false);
  const [impact, setImpact] = useState<ImpactSummary | null>(null);
  const [impactLoading, setImpactLoading] = useState(false);

  const [showDeprecateModal, setShowDeprecateModal] = useState(false);
  const [deprecationNote, setDeprecationNote] = useState("");
  const [supersededById, setSupersededById] = useState<string>("");
  const [activeRefs, setActiveRefs] = useState<ReferenceDataset[]>([]);
  const [submitting, setSubmitting] = useState(false);

  const [versions, setVersions] = useState<ReferenceDataset[] | null>(null);
  const [versionsLoading, setVersionsLoading] = useState(false);
  const [versionsFailed, setVersionsFailed] = useState(false);

  const [cancelling, setCancelling] = useState(false);

  useEffect(() => {
    loadReference();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id, router]);

  // Poll the import-status row while the dataset is in flight so the
  // progress bar updates as the in-process background task makes its way
  // through the source URL. Each read starts after the previous one settles;
  // a 404 (no progress row) or transient failure is retried on the next tick.
  // A terminal progress status stops the watch: the dataset is reloaded once, and a dataset still
  // "uploading" after that is a finished download awaiting Finalize, not more progress.
  // Cancelling is the user's decision to stop watching, before the page navigates away.
  const [importCancelled, setImportCancelled] = useState(false);
  const importStatusPath =
    reference?.status === "uploading" && !importCancelled ? `/api/references/${id}/import-status` : null;
  const importPoll = useResource(
    importStatusPath,
    useCallback(
      (signal: AbortSignal) =>
        api.get<ReferenceImportStatusResponse>(`/api/references/${id}/import-status`, { signal }),
      [id],
    ),
    {
      poll: ({ data }) => (data && isTerminalImport(data.status) ? false : IMPORT_POLL_INTERVAL_MS),
      onSuccess: (s) => {
        // Reload the dataset so the page transitions out of the in-flight banner once the task
        // reaches a terminal state.
        if (isTerminalImport(s.status)) void loadReference();
      },
      onError: (e) => {
        if (!isNotFound(e)) logError(`reading import progress for reference ${id}`, e);
      },
    },
  );
  // A 404 means the progress row does not exist yet. Any other failure is said, because the
  // progress shown is then only the last known state.
  const importStatusUnavailable = importPoll.error !== null && !isNotFound(importPoll.error);
  const importStatus = importPoll.data ?? null;

  async function handleCancelOrDelete() {
    setCancelling(true);
    try {
      await api.post(`/api/references/${id}/import-cancel`);
      setImportCancelled(true);
      router.push("/data/references");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to cancel");
    } finally {
      setCancelling(false);
    }
  }

  const [finalizing, setFinalizing] = useState(false);

  async function handleFinalize() {
    setFinalizing(true);
    try {
      // Keeps checking while bioAF reads the stored files' MD5s (upload_verifying).
      await finalizeReferenceImport(Number(id));
      // Reload the reference so the badge and banner reflect the new
      // 'active' (or 'pending_approval') state without a manual refresh.
      await loadReference();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to finalize");
    } finally {
      setFinalizing(false);
    }
  }

  useEffect(() => {
    if (activeTab === "impact") loadImpact();
    if (activeTab === "versions") loadVersions();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeTab, id]);

  async function loadVersions() {
    if (!reference) return;
    setVersionsLoading(true);
    try {
      const params = new URLSearchParams({
        name: reference.name,
        category: reference.category,
      });
      const data = await api.get<ReferenceDatasetListResponse>(
        `/api/references/by-name?${params}`,
      );
      setVersions(data.references);
      setVersionsFailed(false);
    } catch (e) {
      // "No other versions of this reference exist." is read on the page where
      // a deprecation decision is made. A failed request must not answer it.
      logError(`loading the other versions of reference ${id}`, e);
      setVersions([]);
      setVersionsFailed(true);
    } finally {
      setVersionsLoading(false);
    }
  }

  async function loadReference() {
    try {
      const data = await api.get<ReferenceDatasetDetail>(`/api/references/${id}`);
      setReference(data);
    } catch {
      // handled
    } finally {
      setLoading(false);
    }
  }

  async function loadImpact() {
    setImpactLoading(true);
    setImpactFailed(false);
    try {
      const data = await api.get<ImpactSummary>(`/api/references/${id}/impact`);
      setImpact(data);
    } catch (e) {
      // `// handled` was not true of the tab: `impact` stayed null and
      // `impactLoading` went false, so the Impact tab rendered nothing at all
      // -- a blank panel that reads as "this reference is used by nothing".
      logError(`loading the deprecation impact for reference ${id}`, e);
      setImpact(null);
      setImpactFailed(true);
    } finally {
      setImpactLoading(false);
    }
  }

  async function handleDeprecate() {
    setSubmitting(true);
    try {
      await api.post(`/api/references/${id}/deprecate`, {
        deprecation_note: deprecationNote || null,
        superseded_by_id: supersededById ? Number(supersededById) : null,
      });
      setShowDeprecateModal(false);
      setDeprecationNote("");
      setSupersededById("");
      loadReference();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to deprecate");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleApproveDeprecation() {
    try {
      await api.post(`/api/references/${id}/approve-deprecation`);
      loadReference();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to approve deprecation");
    }
  }

  async function openDeprecateModal() {
    setShowDeprecateModal(true);
    setImpactFailed(false);
    try {
      const [refsData, impactData] = await Promise.all([
        api.get<ReferenceDatasetListResponse>("/api/references?status=active"),
        api.get<ImpactSummary>(`/api/references/${id}/impact`),
      ]);
      setActiveRefs(refsData.references.filter((r) => r.id !== Number(id)));
      setImpact(impactData);
    } catch (e) {
      // `// ignore` left `impact` null, and the dialog only renders the amber warning
      // ("N pipeline runs across M experiments use this reference and will be
      // impacted") when impact is present and non-zero. A failed fetch therefore
      // removed the blast radius from the screen at the exact moment the user was
      // deciding, and looked identical to "nothing uses this reference". Absent and
      // unknown must not render the same.
      logError(`loading the deprecation impact for reference ${id}`, e);
      setImpact(null);
      setImpactFailed(true);
    }
  }

  if (loading) {
    return (
      <main className="flex flex-1 items-center justify-center p-6">
        <LoadingSpinner size="lg" />
      </main>
    );
  }

  if (!reference) {
    return (
      <main className="flex-1 flex items-center justify-center">
        <p className="text-gray-500">Reference dataset not found</p>
      </main>
    );
  }

  const tabs: { key: Tab; label: string }[] = [
    { key: "files", label: `Files (${reference.files.length})` },
    { key: "versions", label: "Versions" },
    { key: "impact", label: "Impact" },
    { key: "details", label: "Details" },
  ];

  return (
    <main className="flex-1 overflow-y-auto p-6">
      <div className="flex items-center gap-4 mb-4">
        <button onClick={() => router.push("/data/references")} className="text-gray-500 hover:text-gray-700">
          &larr; Back
        </button>
        <h1 className="text-2xl font-bold">{reference.name}</h1>
        <span className="text-sm text-gray-500">{reference.version?.startsWith("v") ? reference.version : `v${reference.version}`}</span>
        <ReferenceStatusBadge status={reference.status} size="md" />
      </div>

      <div className="flex items-center gap-3 mb-6 text-sm text-gray-500">
        <span className="capitalize">{reference.category}</span>
        <span>&middot;</span>
        <span className="capitalize">{reference.scope}</span>
        {(canUpload || canDeprecate) && (
          <div className="ml-auto flex gap-2">
            {canUpload && (
              <button
                onClick={() => {
                  const params = new URLSearchParams({
                    mode: "upload",
                    name: reference.name,
                    category: reference.category,
                    scope: reference.scope,
                  });
                  router.push(`/data/references/add?${params}`);
                }}
                className="bg-bioaf-50 text-bioaf-700 border border-bioaf-200 px-3 py-1.5 rounded-md text-sm hover:bg-bioaf-100 transition-colors"
              >
                Upload new version
              </button>
            )}
            {canDeprecate && reference.status === "active" && (
              <button
                onClick={openDeprecateModal}
                className="bg-red-50 text-red-700 border border-red-200 px-3 py-1.5 rounded-md text-sm hover:bg-red-100 transition-colors"
              >
                Deprecate
              </button>
            )}
          </div>
        )}
      </div>

      {reference.status === "uploading" && (
        <div className="bg-blue-50 border border-blue-200 rounded-lg p-4 mb-6 space-y-3">
          <div className="flex items-center justify-between">
            <p className="text-blue-800 font-medium">Import in progress</p>
            <div className="flex gap-2">
              {canUpload &&
                importStatus &&
                (importStatus.status === "finalizing" || importStatus.status === "active") && (
                  <button
                    type="button"
                    onClick={handleFinalize}
                    disabled={finalizing}
                    className="px-3 py-1.5 border border-blue-400 text-blue-800 rounded-md text-sm hover:bg-blue-100 disabled:opacity-50"
                  >
                    {finalizing ? "Finalizing..." : "Finalize import"}
                  </button>
                )}
              {canUpload && (
                <button
                  type="button"
                  onClick={handleCancelOrDelete}
                  disabled={cancelling}
                  className="px-3 py-1.5 border border-red-300 text-red-700 rounded-md text-sm hover:bg-red-50 disabled:opacity-50"
                >
                  {cancelling ? "Cancelling..." : "Cancel import"}
                </button>
              )}
            </div>
          </div>
          {importStatusUnavailable && (
            <p data-testid="import-status-unavailable" role="status" className="text-sm text-amber-700">
              Import progress could not be read. What is shown is the last known state; bioAF keeps checking.
            </p>
          )}
          {importStatus && (
            <>
              <div className="text-sm text-blue-900">
                Status: <span className="font-mono">{importStatus.status}</span>
                {importStatus.progress_pct != null && <>, {importStatus.progress_pct}%</>}
              </div>
              {importStatus.total_bytes != null && (
                <div className="text-sm text-blue-900">
                  {formatBytes(importStatus.bytes_downloaded, "reference", { missing: NOT_SET })} / {formatBytes(importStatus.total_bytes, "reference", { missing: NOT_SET })}
                </div>
              )}
              <div className="bg-blue-100 h-2 rounded overflow-hidden">
                <div
                  className="bg-bioaf-600 h-2 transition-all"
                  style={{ width: `${importStatus.progress_pct ?? 0}%` }}
                />
              </div>
            </>
          )}
        </div>
      )}

      {reference.status === "failed" && (
        <div className="bg-red-50 border border-red-200 rounded-lg p-4 mb-6 flex items-start justify-between gap-4">
          <div>
            <p className="text-red-800 font-medium">Import failed</p>
            {reference.deprecation_note && (
              <p className="text-red-700 text-sm mt-1">{reference.deprecation_note}</p>
            )}
          </div>
          {canUpload && (
            <button
              type="button"
              onClick={handleCancelOrDelete}
              disabled={cancelling}
              className="px-3 py-1.5 border border-red-300 text-red-700 rounded-md text-sm hover:bg-red-100 disabled:opacity-50 shrink-0"
            >
              {cancelling ? "Deleting..." : "Delete"}
            </button>
          )}
        </div>
      )}

      {reference.status === "deprecated" && (
        <div className="bg-red-50 border border-red-200 rounded-lg p-4 mb-6">
          <p className="text-red-800 font-medium">This reference dataset has been deprecated.</p>
          {reference.deprecation_note && (
            <p className="text-red-700 text-sm mt-1">{reference.deprecation_note}</p>
          )}
          {reference.superseded_by_id && (
            <p className="text-red-700 text-sm mt-1">
              Superseded by{" "}
              <button
                onClick={() => router.push(`/data/references/${reference.superseded_by_id}`)}
                className="underline hover:text-red-900"
              >
                reference #{reference.superseded_by_id}
              </button>
            </p>
          )}
        </div>
      )}

      {reference.status === "pending_approval" && (
        <div className="bg-yellow-50 border border-yellow-200 rounded-lg p-4 mb-6 flex items-center justify-between">
          <div>
            <p className="text-yellow-800 font-medium">This reference dataset is pending deprecation approval.</p>
            {reference.deprecation_note && (
              <p className="text-yellow-700 text-sm mt-1">{reference.deprecation_note}</p>
            )}
          </div>
          {canApproveDeprecation && (
            <button
              onClick={handleApproveDeprecation}
              className="bg-yellow-600 text-white px-4 py-2 rounded-md text-sm hover:bg-yellow-700 transition-colors"
            >
              Approve Deprecation
            </button>
          )}
        </div>
      )}

      <TabList label="Reference sections" ids={tabIds} tabs={tabs} selected={activeTab} onSelect={setActiveTab} />

      <TabPanel ids={tabIds} tabKey={activeTab}>
        {activeTab === "files" && (
          <Card padding="none" className="overflow-x-auto">
            <table className="min-w-full divide-y divide-gray-200">
              <thead className="bg-gray-50">
                <tr>
                  <th scope="col" className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase">Filename</th>
                  <th scope="col" className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase">Type</th>
                  <th scope="col" className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase">Size</th>
                  <th scope="col" className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase">MD5 Checksum</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-gray-200">
                {reference.files.map((file) => (
                  <tr key={file.id} className="hover:bg-gray-50">
                    <td className="px-6 py-4 text-sm font-medium text-gray-900">{file.filename}</td>
                    <td className="px-6 py-4 text-sm text-gray-500">{file.file_type || NOT_SET}</td>
                    <td className="px-6 py-4 text-sm text-gray-500">{formatBytes(file.size_bytes, "reference", { missing: NOT_SET })}</td>
                    <td className="px-6 py-4 text-sm text-gray-500 font-mono text-xs">
                      {file.md5_checksum || NOT_SET}
                    </td>
                  </tr>
                ))}
                {reference.files.length === 0 && (
                  <tr>
                    <td colSpan={4} className="px-6 py-8 text-center text-gray-500">
                      No files uploaded
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </Card>
        )}

        {activeTab === "versions" && (
          <Card padding="none" className="overflow-x-auto">
            {versionsLoading && (
              <div className="flex justify-center py-12">
                <LoadingSpinner size="lg" />
              </div>
            )}
            {!versionsLoading && versions && versions.length > 0 && (
              <table className="min-w-full divide-y divide-gray-200">
                <thead className="bg-gray-50">
                  <tr>
                    <th scope="col" className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase">Version</th>
                    <th scope="col" className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase">Status</th>
                    <th scope="col" className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase">Created</th>
                    <th scope="col" className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase">Notes</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-gray-200">
                  {versions.map((v) => {
                    const isCurrent = v.id === Number(id);
                    return (
                      <tr
                        key={v.id}
                        className={
                          isCurrent
                            ? "bg-bioaf-50"
                            : v.status === "deprecated"
                              ? "text-gray-500 hover:bg-gray-50"
                              : "hover:bg-gray-50"
                        }
                      >
                        <td className="px-6 py-4 text-sm font-medium">
                          {isCurrent ? (
                            <span>
                              {v.version}{" "}
                              <span className="ml-2 text-xs uppercase tracking-wide text-bioaf-600">
                                current
                              </span>
                            </span>
                          ) : (
                            <a
                              href={`/data/references/${v.id}`}
                              className="text-bioaf-700 hover:underline"
                            >
                              {v.version}
                            </a>
                          )}
                        </td>
                        <td className="px-6 py-4">
                          <ReferenceStatusBadge status={v.status} />
                        </td>
                        <td className="px-6 py-4 text-sm text-gray-500">
                          {formatRecordedTime(v.created_at, "date")}
                        </td>
                        <td className="px-6 py-4 text-sm text-gray-500">
                          {v.deprecation_note ?? NOT_SET}
                          {v.superseded_by_id && (
                            <span> (superseded by #{v.superseded_by_id})</span>
                          )}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            )}
            {!versionsLoading && versionsFailed && (
              <div className="px-6 py-12" data-testid="versions-load-failed">
                <ErrorState
                  message={loadFailureMessage("This reference's other versions")}
                  onRetry={loadVersions}
                />
              </div>
            )}
            {!versionsLoading && !versionsFailed && versions && versions.length === 0 && (
              <div className="px-6 py-12 text-center text-gray-500">
                No other versions of this reference exist.
              </div>
            )}
          </Card>
        )}

        {activeTab === "impact" && (
          <div>
            {impactLoading ? (
              <div className="flex justify-center py-12">
                <LoadingSpinner size="lg" />
              </div>
            ) : impactFailed ? (
              <div data-testid="impact-load-failed">
                <ErrorState
                  message={loadFailureMessage("What uses this reference")}
                  onRetry={loadImpact}
                />
              </div>
            ) : impact ? (
              <div className="space-y-6">
                <div className="grid grid-cols-2 gap-4">
                  <Card>
                    <p className="text-sm text-gray-500">Total Pipeline Runs</p>
                    <p className="text-3xl font-bold mt-1">{impact.total_pipeline_runs}</p>
                  </Card>
                  <Card>
                    <p className="text-sm text-gray-500">Total Experiments</p>
                    <p className="text-3xl font-bold mt-1">{impact.total_experiments}</p>
                  </Card>
                </div>

                {impact.pipeline_runs.length > 0 && (
                  <Card padding="none" className="overflow-x-auto">
                    <div className="px-6 py-4 border-b">
                      <h3 className="font-semibold">Pipeline Runs Using This Reference</h3>
                    </div>
                    <table className="min-w-full divide-y divide-gray-200">
                      <thead className="bg-gray-50">
                        <tr>
                          <th scope="col" className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase">Pipeline</th>
                          <th scope="col" className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase">Version</th>
                          <th scope="col" className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase">Experiment</th>
                          <th scope="col" className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase">Status</th>
                          <th scope="col" className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase">Review</th>
                          <th scope="col" className="px-6 py-3 text-left text-xs font-medium text-gray-500 uppercase">Completed</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-gray-200">
                        {impact.pipeline_runs.map((run) => (
                          <tr
                            key={run.pipeline_run_id}
                            className="hover:bg-gray-50 cursor-pointer"
                            {...clickableRow(() => router.push(`/pipelines/runs/${run.pipeline_run_id}`))}
                          >
                            <td className="px-6 py-4 text-sm font-medium text-gray-900">{run.pipeline_name}</td>
                            <td className="px-6 py-4 text-sm text-gray-500">{run.pipeline_version || NOT_SET}</td>
                            <td className="px-6 py-4 text-sm text-gray-500">{run.experiment_name || NOT_SET}</td>
                            <td className="px-6 py-4 text-sm text-gray-500">{run.status}</td>
                            <td className="px-6 py-4 text-sm text-gray-500">{run.review_verdict || NOT_SET}</td>
                            <td className="px-6 py-4 text-sm text-gray-500">
                              {formatRecordedTime(run.completed_at, "date")}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </Card>
                )}

                {impact.pipeline_runs.length === 0 && (
                  <Card padding="none" className="p-12 text-center">
                    <p className="text-gray-500">No pipeline runs are using this reference dataset.</p>
                  </Card>
                )}
              </div>
            ) : (
              <Card padding="none" className="p-12 text-center">
                <p className="text-gray-500">Unable to load impact data.</p>
              </Card>
            )}
          </div>
        )}

        {activeTab === "details" && (
          <Card>
            <h2 className="text-lg font-semibold mb-4">Reference Details</h2>
            <dl className="space-y-3">
              <div>
                <dt className="text-sm text-gray-500">Uploaded By</dt>
                <dd className="text-sm">
                  {reference.uploaded_by
                    ? reference.uploaded_by.name || reference.uploaded_by.email
                    : NOT_SET}
                </dd>
              </div>
              {reference.approved_by && (
                <div>
                  <dt className="text-sm text-gray-500">Approved By</dt>
                  <dd className="text-sm">
                    {reference.approved_by.name || reference.approved_by.email}
                  </dd>
                </div>
              )}
              <div>
                <dt className="text-sm text-gray-500">Source URL</dt>
                <dd className="text-sm">
                  {reference.source_url ? (
                    <a
                      href={reference.source_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="text-bioaf-600 hover:underline"
                    >
                      {reference.source_url}
                    </a>
                  ) : (
                    NOT_SET
                  )}
                </dd>
              </div>
              <div>
                <dt className="text-sm text-gray-500">GCS Prefix</dt>
                <dd className="text-sm font-mono text-xs text-gray-600">{reference.gcs_prefix}</dd>
              </div>
              <div>
                <dt className="text-sm text-gray-500">Total Size</dt>
                <dd className="text-sm">{formatBytes(reference.total_size_bytes, "reference", { missing: NOT_SET })}</dd>
              </div>
              <div>
                <dt className="text-sm text-gray-500">File Count</dt>
                <dd className="text-sm">{reference.file_count ?? NOT_SET}</dd>
              </div>
              <div>
                <dt className="text-sm text-gray-500">Created</dt>
                <dd className="text-sm">{formatRecordedTime(reference.created_at)}</dd>
              </div>
            </dl>
          </Card>
        )}
      </TabPanel>

      {/* Deprecation Modal */}
      <Modal
        open={showDeprecateModal}
        title="Deprecate Reference Dataset"
        onClose={() => setShowDeprecateModal(false)}
        size="md"
        footer={
          <>
          <button
            onClick={() => {
              setShowDeprecateModal(false);
              setDeprecationNote("");
              setSupersededById("");
            }}
            className="border border-gray-300 px-4 py-2 rounded-md text-sm hover:bg-gray-50"
          >
            Cancel
          </button>
          <Button variant="danger"
            onClick={handleDeprecate}
            disabled={submitting}>
            {submitting ? "Submitting..." : "Deprecate"}
          </Button>
          </>
        }
      >
        <p className="text-sm text-gray-500 mb-4">
          This will mark &quot;{reference.name}&quot; as pending deprecation approval.
        </p>
        {impactFailed && (
          <div
            data-testid="deprecate-impact-unknown"
            role="status"
            className="bg-amber-50 border border-amber-200 rounded-md p-3 mb-4"
          >
            <p className="text-sm text-amber-800 font-medium">
              How many pipeline runs and experiments use this reference could not be loaded, so
              the impact of deprecating it is unknown. The technical detail is in the application
              logs.
            </p>
          </div>
        )}
        {impact && impact.total_pipeline_runs > 0 && (
          <div className="bg-amber-50 border border-amber-200 rounded-md p-3 mb-4">
            <p className="text-sm text-amber-800 font-medium">
              {impact.total_pipeline_runs} pipeline run{impact.total_pipeline_runs !== 1 ? "s" : ""} across {impact.total_experiments} experiment{impact.total_experiments !== 1 ? "s" : ""} use this reference and will be impacted.
            </p>
          </div>
        )}
        <div className="space-y-4">
          <div>
            <label htmlFor="deprecation-note" className="block text-sm font-medium text-gray-700 mb-1">
              Deprecation Note
            </label>
            <textarea id="deprecation-note"
              value={deprecationNote}
              onChange={(e) => setDeprecationNote(e.target.value)}
              rows={3}
              className="w-full border border-gray-300 rounded-md px-3 py-2 text-sm"
              placeholder="Reason for deprecation..."
            />
          </div>
          <div>
            <label htmlFor="superseded-by-optional" className="block text-sm font-medium text-gray-700 mb-1">
              Superseded By (optional)
            </label>
            <select id="superseded-by-optional"
              value={supersededById}
              onChange={(e) => setSupersededById(e.target.value)}
              className="w-full border border-gray-300 rounded-md px-3 py-2 text-sm"
            >
              <option value="">None</option>
              {activeRefs.map((r) => (
                <option key={r.id} value={String(r.id)}>
                  {r.name} v{r.version}
                </option>
              ))}
            </select>
          </div>
        </div>
      </Modal>
    </main>
  );
}

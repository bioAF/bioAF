"use client";

import { useEffect, useState } from "react";
import { isAuthenticated } from "@/lib/auth";
import { api } from "@/lib/api";
import { knownProvider } from "@/lib/cloudProvider";
import { onSessionReset, sessionGeneration } from "@/lib/session";

// One selectable compute+storage stack with provider-appropriate labels. Mirrors
// the backend StackOption (app/schemas/infrastructure.py); the backend is the
// source of truth for which combos are valid/available on the install's cloud.
export interface StackOption {
  compute_stack: string; // "kubernetes" | "slurm"
  storage_backend: string; // "gcs" | "s3" | "nfs"
  label: string; // combined, e.g. "Kubernetes + GCS"
  compute_label: string; // e.g. "Kubernetes (GKE)" / "Kubernetes (EKS)"
  storage_label: string; // e.g. "GCS" / "S3" / "NFS"
  available: boolean; // selectable today (SLURM is not yet)
  recommended: boolean;
}

export interface StackOptionsResponse {
  cloud_provider: string;
  options: StackOption[];
}

// What /stack-options returns on a GCP install. Kept as a reference value (tests and fixtures); the
// hook never presents it as the install's provider: until the endpoint answers, the provider is
// unknown and every consumer shows neutral wording.
export const DEFAULT_STACK_OPTIONS: StackOptionsResponse = {
  cloud_provider: "gcp",
  options: [
    {
      compute_stack: "kubernetes",
      storage_backend: "gcs",
      label: "Kubernetes + GCS",
      compute_label: "Kubernetes (GKE)",
      storage_label: "GCS",
      available: true,
      recommended: true,
    },
    {
      compute_stack: "slurm",
      storage_backend: "nfs",
      label: "SLURM + NFS",
      compute_label: "SLURM",
      storage_label: "NFS",
      available: false,
      recommended: false,
    },
  ],
};

/** Module-level cache of the endpoint's answer, so navigation doesn't re-fetch or flash loading. */
let cached: StackOptionsResponse | null = null;
let fetchPromise: Promise<boolean> | null = null;

/** Invalidate the module-level cache so the next render re-fetches. */
export function invalidateStackOptionsCache() {
  cached = null;
  fetchPromise = null;
}

// The endpoint requires infrastructure:view, so the answer is the signed-in user's: it ends with
// the session.
onSessionReset(invalidateStackOptionsCache);

/**
 * The install's stack options (GCP -> GKE+GCS, AWS -> EKS+S3, ...), read from the backend
 * /stack-options endpoint (the same cloud-provider POLICY the BAL uses).
 *
 * Until the endpoint answers (loading, signed out, or a failed read) the provider is unknown:
 * ``cloudProvider`` and ``kubernetesOption`` are null and ``options`` is empty, so no consumer can
 * present, request or act on a provider by default. A failed read is not cached: ``retry`` (or the
 * next mount) reads again.
 */
export function useStackOptions() {
  const [data, setData] = useState<StackOptionsResponse | null>(cached);
  const [loading, setLoading] = useState(!cached);
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    if (!isAuthenticated()) {
      setData(null);
      setFailed(false);
      setLoading(false);
      return;
    }
    if (cached) {
      setData(cached);
      setFailed(false);
      setLoading(false);
      return;
    }
    setLoading(true);
    const generation = sessionGeneration();
    const current = () => generation === sessionGeneration();
    if (!fetchPromise) {
      const request: Promise<boolean> = api
        .get<StackOptionsResponse>("/api/v1/infrastructure/stack-options")
        .then((resp) => {
          if (current() && resp && knownProvider(resp.cloud_provider) !== null && Array.isArray(resp.options)) {
            cached = resp;
            return true;
          }
          return false;
        })
        .catch(() => false)
        .finally(() => {
          // A failed read is not kept: the next attempt reads again.
          if (!cached && fetchPromise === request) fetchPromise = null;
        });
      fetchPromise = request;
    }
    let live = true;
    fetchPromise.then((ok) => {
      if (!live || !current()) return;
      setData(ok ? cached : null);
      setFailed(!ok);
      setLoading(false);
    });
    return () => {
      live = false;
    };
  }, [attempt]);

  const providerKnown = data !== null;
  return {
    /** The install's provider ("gcp", "aws", ...), or null while it is not known. */
    cloudProvider: data?.cloud_provider ?? null,
    providerKnown,
    /** The read failed (not merely loading): show a retryable unknown state. */
    providerFailed: failed,
    retry: () => {
      invalidateStackOptionsCache();
      setAttempt((n) => n + 1);
    },
    options: data?.options ?? [],
    // The kubernetes (object-store) option is the one the setup UI features as
    // the recommended choice; expose it directly for label rendering.
    kubernetesOption: data?.options.find((o) => o.compute_stack === "kubernetes") ?? null,
    loading,
  };
}

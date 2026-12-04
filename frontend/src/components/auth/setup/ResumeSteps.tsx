"use client";

import { Button } from "@/components/ui/Button";
import { api } from "@/lib/api";
import { useResource } from "@/hooks/useResource";
import { usePermissionGate } from "@/hooks/useInfrastructureActions";
import type { DeployComponentStatus } from "./InfrastructureSteps";

/**
 * Views for reviewing an unfinished setup (project 12A, approved D3). Views only: the wizard
 * decides what runs, and rendering one of these never starts or repeats infrastructure work.
 */

/** The parts of an infrastructure operation the setup review shows. */
export interface SetupOperation {
  id: number;
  action: string;
  status: string;
  accepted_at: string;
  started_at?: string | null;
}

const STATE_LABELS: Record<string, string> = {
  accepted: "Queued",
  running: "Running",
  stopping: "Stopping",
  succeeded: "Finished",
  failed: "Failed",
  cancelled: "Cancelled",
  interrupted: "Interrupted",
  recovery_required: "Needs recovery",
};

export function deploymentStateLabel(status: string): string {
  return STATE_LABELS[status] ?? status;
}

/** Work that still holds or is about to hold the installation's infrastructure exclusion. */
export function isActiveOperation(status: string): boolean {
  return status === "accepted" || status === "running" || status === "stopping";
}

/** One sentence for a recorded compute deployment's state, shared by every setup view of it. */
export function deploymentSummary(op: SetupOperation): string {
  if (op.status === "succeeded") return "The last infrastructure deployment finished.";
  if (isActiveOperation(op.status)) {
    return `An infrastructure deployment is ${deploymentStateLabel(op.status).toLowerCase()}.`;
  }
  return `The last infrastructure deployment didn't finish (${deploymentStateLabel(op.status)}).`;
}

function isOperation(value: unknown): value is SetupOperation {
  return (
    !!value &&
    typeof value === "object" &&
    typeof (value as SetupOperation).id === "number" &&
    typeof (value as SetupOperation).status === "string"
  );
}

/**
 * The compute deployment as the operation owner records it: operation ``id`` when known, otherwise
 * the latest compute deployment (null when none is recorded). An answer that is not an operation
 * record is a failed read, never "nothing exists".
 */
export async function readDeployment(signal: AbortSignal | undefined, id: number | null): Promise<SetupOperation | null> {
  if (id !== null) {
    const op = await api.get<unknown>(`/api/v1/infrastructure/operations/${id}`, { signal });
    if (!isOperation(op)) throw new Error("The deployment's status could not be read.");
    return op;
  }
  const history = await api.get<{ operations?: unknown }>(
    "/api/v1/infrastructure/operations?action=compute_deploy&limit=1",
    { signal },
  );
  if (!history || !Array.isArray(history.operations)) throw new Error("The deployment history could not be read.");
  const latest: unknown = history.operations[0];
  if (latest === undefined) return null;
  if (!isOperation(latest)) throw new Error("The deployment history could not be read.");
  return latest;
}

export function ResumeSummary({
  deploymentState,
  onViewDeployment,
  onReview,
}: {
  deploymentState: string | null;
  onViewDeployment: () => void;
  onReview: () => void;
}) {
  return (
    <div className="space-y-4" data-testid="setup-resume-summary">
      <h2 className="text-xl font-semibold">Finish setting up bioAF</h2>
      <p className="text-sm text-gray-600">Review your saved settings to finish setup.</p>
      {deploymentState && (
        <p className="text-sm text-gray-700">
          Infrastructure deployment: {deploymentState}{" "}
          <button type="button" onClick={onViewDeployment} className="text-bioaf-600 hover:underline">
            View deployment
          </button>
        </p>
      )}
      <Button className="w-full" onClick={onReview}>
        Review saved setup
      </Button>
    </div>
  );
}

function startedAt(op: SetupOperation): string {
  return new Date(op.started_at || op.accepted_at).toLocaleString();
}

/**
 * Replaces the create flow when a compute deployment already exists. Retry needs the deploy
 * permission as well as ``retryUnblocked`` (nothing holds the infrastructure exclusion, history was
 * read, and no recovery acknowledgement is outstanding). Rendered only for a signed-in reviewer.
 */
export function ExistingDeploymentStep({
  operation,
  deployStatus,
  retryUnblocked,
  onViewDetails,
  onContinue,
  onRetry,
}: {
  operation: SetupOperation;
  deployStatus: DeployComponentStatus[];
  retryUnblocked: boolean;
  onViewDetails: () => void;
  onContinue: () => void;
  onRetry: () => void;
}) {
  const permission = usePermissionGate<"deploy">("infrastructure");
  const retryAvailable = retryUnblocked && permission.allowed("deploy");
  if (isActiveOperation(operation.status)) {
    return (
      <div className="space-y-4">
        <div className="p-4 bg-blue-50 border border-blue-200 rounded space-y-1">
          <p className="text-sm font-medium text-blue-900">Deployment already in progress</p>
          <p className="text-sm text-blue-800">
            Started {startedAt(operation)}. This usually takes 10-15 minutes.
          </p>
        </div>
        {deployStatus.length > 0 && (
          <div className="border border-gray-200 rounded divide-y">
            {deployStatus.map((c) => (
              <div key={c.key} className="flex items-center justify-between px-3 py-2 text-sm">
                <span className="font-medium">{c.name}</span>
                <span className="text-xs text-gray-600">{c.status}</span>
              </div>
            ))}
          </div>
        )}
        {operation.status === "stopping" && (
          <button type="button" onClick={onViewDetails} className="text-sm text-bioaf-600 hover:underline">
            View details
          </button>
        )}
        <Button className="w-full" onClick={onContinue}>
          Continue to components
        </Button>
      </div>
    );
  }
  return (
    <div className="space-y-4">
      <div className="p-4 bg-amber-50 border border-amber-200 rounded space-y-1">
        <p className="text-sm font-medium text-amber-900">The last deployment didn&apos;t finish</p>
        <p className="text-sm text-amber-800">Your settings are saved. Review what happened before trying again.</p>
      </div>
      <button type="button" onClick={onViewDetails} className="text-sm text-bioaf-600 hover:underline">
        View details
      </button>
      <Button className="w-full" onClick={onRetry} disabled={!retryAvailable}>
        Retry deployment
      </Button>
    </div>
  );
}

function isOperationList(value: unknown): value is { operations: SetupOperation[] } {
  return !!value && typeof value === "object" && Array.isArray((value as { operations?: unknown }).operations);
}

/**
 * Recovery inside setup while a deployment request is unconfirmed: the recorded compute deployments,
 * each opened in the existing operation viewer (same endpoints and permissions as Infrastructure,
 * which setup cannot reach until it is complete). Listing them never settles the request.
 */
export function RecentDeployments({ onView }: { onView: (operationId: number) => void }) {
  const recent = useResource<{ operations: SetupOperation[] }>("setup:recent-deployments", async (signal) => {
    const answer = await api.get<unknown>("/api/v1/infrastructure/operations?action=compute_deploy&limit=5", {
      signal,
    });
    if (!isOperationList(answer)) throw new Error("The deployment history could not be read.");
    return answer;
  });
  return (
    <div data-testid="recent-deployments" className="space-y-2">
      <p className="text-sm font-medium text-gray-700">Recent deployments</p>
      {recent.data === undefined && recent.error != null ? (
        <div className="space-y-2">
          <p className="text-sm text-gray-600">The deployment history couldn&apos;t be read.</p>
          <button type="button" onClick={() => void recent.refresh()} className="text-sm text-bioaf-600 hover:underline">
            Try again
          </button>
        </div>
      ) : recent.data === undefined ? (
        <p className="text-sm text-gray-500">Loading deployment history.</p>
      ) : recent.data.operations.length === 0 ? (
        <p className="text-sm text-gray-600">No deployment is recorded yet.</p>
      ) : (
        <ul className="border border-gray-200 rounded divide-y">
          {recent.data.operations.map((op) => (
            <li key={op.id} className="flex items-center justify-between px-3 py-2 text-sm">
              <span>
                {deploymentStateLabel(op.status)}, {startedAt(op)}
              </span>
              <button type="button" onClick={() => onView(op.id)} className="text-bioaf-600 hover:underline">
                View details
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

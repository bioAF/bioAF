"use client";

import { Button } from "@/components/ui/Button";
import { LoadingSpinner } from "@/components/shared/LoadingSpinner";
import type { SettingsRead } from "./useCloudCredentials";

/**
 * The credentials step before its form: the saved settings could not be read (unknown, with
 * Retry), are still being read, or were saved and validated (Continue, or Edit to change them).
 * Returns null when the form should be shown.
 */
export function CredentialsReview({
  cloudLabel,
  read,
  configured,
  editing,
  saved,
  onContinue,
  onEdit,
  onSkip,
}: {
  cloudLabel: string;
  read: SettingsRead;
  configured: boolean;
  editing: boolean;
  /** The saved values to show, as label/value pairs. */
  saved: Array<[string, string]>;
  onContinue: () => void;
  onEdit: () => void;
  onSkip: () => void;
}) {
  if (read.failed) {
    return (
      <div className="space-y-4">
        <p className="text-sm text-gray-700">
          Your saved {cloudLabel} settings couldn&apos;t be loaded, so bioAF does not know whether they
          are configured. Nothing was changed.
        </p>
        <Button onClick={read.retry}>Retry</Button>
        <button onClick={onSkip} className="w-full text-gray-500 text-sm hover:text-gray-700">
          Do this later
        </button>
      </div>
    );
  }
  if (read.loading) {
    return (
      <div className="flex justify-center py-8">
        <LoadingSpinner size="lg" />
      </div>
    );
  }
  if (!configured || editing) return null;
  return (
    <div className="space-y-4">
      <div data-testid="credentials-configured" className="p-4 bg-green-50 border border-green-200 rounded space-y-2">
        <p className="text-sm font-medium text-green-900">Configured</p>
        <p className="text-sm text-green-800">
          These {cloudLabel} settings were saved and validated. Continue to keep them, or edit them.
        </p>
        <dl className="text-xs text-gray-700 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
          {saved
            .filter(([, value]) => value)
            .map(([label, value]) => (
              <div key={label} className="contents">
                <dt className="font-medium">{label}</dt>
                <dd className="font-mono break-all">{value}</dd>
              </div>
            ))}
        </dl>
      </div>
      <Button className="w-full" onClick={onContinue}>
        Continue
      </Button>
      <button onClick={onEdit} className="w-full text-sm text-bioaf-600 hover:underline">
        Edit
      </button>
    </div>
  );
}

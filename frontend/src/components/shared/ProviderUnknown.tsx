"use client";

import type { ReactNode } from "react";
import { Button } from "@/components/ui/Button";

/**
 * Shown where a view depends on the install's cloud provider and it is not known: still being read,
 * or the read failed (with Retry). Neither provider's settings are shown or requested.
 */
export function ProviderUnknown({
  failed,
  onRetry,
  children,
}: {
  failed: boolean;
  onRetry: () => void;
  /** Further actions that do not depend on the provider (e.g. "Do this later"). */
  children?: ReactNode;
}) {
  return (
    <div data-testid="cloud-provider-unknown" className="space-y-3">
      {failed ? (
        <>
          <p className="text-sm text-gray-700">
            bioAF couldn&apos;t confirm which cloud this installation runs on, so its cloud settings are
            not shown.
          </p>
          <Button onClick={onRetry}>Retry</Button>
        </>
      ) : (
        <p className="text-sm text-gray-500">Checking which cloud this installation runs on.</p>
      )}
      {children}
    </div>
  );
}

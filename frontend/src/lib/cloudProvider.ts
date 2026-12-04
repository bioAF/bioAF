/**
 * The install's cloud provider as bioAF knows it. One policy for every reader (the authenticated
 * stack-options hook and setup's unauthenticated bootstrap status): an answer that does not name a
 * provider, a failed read, and a read still in flight are all unknown (null), never a default.
 */
export function knownProvider(value: unknown): string | null {
  return typeof value === "string" && value.trim() !== "" ? value : null;
}

/** The provider's short name for labels, or neutral wording while it is unknown. */
export function providerLabel(provider: string | null): string {
  if (provider === "aws") return "AWS";
  if (provider === "gcp") return "GCP";
  return "Cloud";
}

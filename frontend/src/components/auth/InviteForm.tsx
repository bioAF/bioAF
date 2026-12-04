"use client";

import { useState } from "react";
import { api } from "@/lib/api";
import type { Role } from "@/lib/types";
import { Button } from "@/components/ui/Button";

interface InviteFormProps {
  roles?: Role[];
  /** Accounts were created: the page refreshes its user list. */
  onInvited?: () => void;
}

type InvitationEmail = "sent" | "not_configured" | "failed";

interface InviteResult {
  email: string;
  status: string;
  invitation_email?: InvitationEmail | null;
}

const MANUAL_NEXT_STEP = "Open the account, use Set Password Manually, then Activate it.";

/** What happened to one address: the account and its invitation email are separate outcomes. */
function describeResult(r: InviteResult): string {
  if (r.status === "already_exists") return "already exists, nothing changed";
  if (r.status !== "invited") return r.status;
  switch (r.invitation_email) {
    case "sent":
      return "Account created; invitation email sent.";
    case "not_configured":
      return `Account created; email (SMTP) is not set up, so no invitation email was sent. ${MANUAL_NEXT_STEP}`;
    case "failed":
      return `Account created, but the invitation email could not be sent. ${MANUAL_NEXT_STEP}`;
    default:
      return "invited";
  }
}

export function InviteForm({ roles = [], onInvited }: InviteFormProps) {
  const [email, setEmail] = useState("");
  const [selectedRoleName, setSelectedRoleName] = useState("");
  const [bulkEmails, setBulkEmails] = useState("");
  const [results, setResults] = useState<InviteResult[]>([]);
  const [error, setError] = useState("");

  // Default to first non-admin role, or first role
  const defaultRole = roles.find((r) => r.name !== "admin") || roles[0];
  const activeRole = selectedRoleName || defaultRole?.name || "";
  const activeRoleId = roles.find((r) => r.name === activeRole)?.id;

  const handleInvite = async () => {
    setError("");
    if (!activeRoleId) { setError("No role selected"); return; }
    try {
      const created = await api.post<{ invitation_email?: InvitationEmail }>("/api/users", {
        email,
        role_id: activeRoleId,
      });
      setResults((prev) => [...prev, { email, status: "invited", invitation_email: created?.invitation_email }]);
      setEmail("");
      onInvited?.();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to invite user");
    }
  };

  const handleBulkInvite = async () => {
    setError("");
    if (!activeRoleId) { setError("No role selected"); return; }
    const emails = bulkEmails
      .split(/[\n,]/)
      .map((e) => e.trim())
      .filter((e) => e);

    if (emails.length === 0) return;

    try {
      const response = await api.post<{ results: InviteResult[] }>("/api/users/bulk-invite", {
        invites: emails.map((e) => ({ email: e, role_id: activeRoleId })),
      });
      setResults((prev) => [...prev, ...response.results]);
      setBulkEmails("");
      if (response.results.some((r) => r.status === "invited")) onInvited?.();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to bulk invite");
    }
  };

  return (
    <div className="space-y-4">
      {error && (
        <div className="p-3 bg-red-50 border border-red-200 text-red-700 rounded text-sm">
          {error}
        </div>
      )}

      <div className="flex gap-2">
        <input aria-label="Email address"
          type="email"
          value={email}
          onChange={(e) => setEmail(e.target.value)}
          placeholder="Email address"
          className="flex-1 px-3 py-2 border rounded focus:ring-2 focus:ring-bioaf-500"
        />
        <select aria-label="Active role"
          value={activeRole}
          onChange={(e) => setSelectedRoleName(e.target.value)}
          className="px-3 py-2 border rounded"
        >
          {roles.map((r) => (
            <option key={r.id} value={r.name}>{r.name}</option>
          ))}
        </select>
        <Button
          onClick={handleInvite}>
          Invite
        </Button>
      </div>

      <div>
        <label htmlFor="bulk-invite-emails" className="block text-sm font-medium text-gray-700 mb-1">
          Bulk invite (one email per line or comma-separated)
        </label>
        <textarea
          id="bulk-invite-emails"
          value={bulkEmails}
          onChange={(e) => setBulkEmails(e.target.value)}
          rows={3}
          className="w-full px-3 py-2 border rounded focus:ring-2 focus:ring-bioaf-500"
          placeholder="user1@example.com&#10;user2@example.com"
        />
        <button
          onClick={handleBulkInvite}
          className="mt-2 px-4 py-2 bg-gray-600 text-white rounded hover:bg-gray-700 text-sm"
        >
          Bulk Invite
        </button>
      </div>

      {results.length > 0 && (
        <div className="text-sm">
          <h4 className="font-medium mb-1">Invited:</h4>
          {results.map((r, i) => (
            <p key={i} className="text-gray-600">
              {r.email}: {describeResult(r)}
            </p>
          ))}
        </div>
      )}
    </div>
  );
}

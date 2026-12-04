/**
 * Setup follows the same unknown-provider policy as the rest of bioAF: when the bootstrap status
 * does not name the install's cloud (the read failed, or it named none), the credentials step is
 * neutral with Retry, and neither cloud's settings are read or offered.
 */
import { render, screen, waitFor } from "@/testing/renderWithProviders";
import userEvent from "@testing-library/user-event";
import { fakeServer, type RecordedRequest } from "@/testing/fakeServer";

jest.mock("next/navigation", () => ({ useRouter: () => ({ push: jest.fn(), replace: jest.fn() }) }));
jest.mock("@/lib/navigation", () => ({ navigateToLogin: jest.fn() }));

import { SetupWizard } from "./SetupWizard";
import { endSession, startSession } from "@/lib/session";

function server(status: () => { status?: number; json: unknown }) {
  return fakeServer([
    ["/api/bootstrap/status", status],
    ["/api/bootstrap/org-settings", { json: { org_name: "Lab North" } }],
    [
      "/api/system-settings",
      { json: { install_metrics: { preference: "enabled", revision: 1, notice_version: "2026-11-15" } } },
    ],
    ["/api/v1/settings/aws", { json: { aws_account_id: "043600000001", aws_region: "us-west-1", org_slug: "north" } }],
    ["/api/v1/settings/gcp", { json: { gcp_project_id: "lab-north" } }],
    ["/api/bootstrap/smtp-settings", { json: { configured: false } }],
    ["/api/components", { json: { components: [] } }],
    ["/api/v1/infrastructure/operations/active", { json: { busy: false, operation: null } }],
    ["/api/v1/infrastructure/operations", { json: { operations: [] } }],
    ["/api/auth/me", { json: { role_name: "admin", permissions: [] } }],
  ]);
}

const settingsReads = (requests: RecordedRequest[]) =>
  requests.filter((r) => r.url.includes("/api/v1/settings/")).map((r) => new URL(r.url, "http://x").pathname);

async function toCredentials(user: ReturnType<typeof userEvent.setup>) {
  await user.click(await screen.findByRole("button", { name: "Review saved setup" }));
  await screen.findByRole("heading", { name: "Organization Name" });
  await user.click(screen.getByRole("button", { name: /save|continue/i }));
}

beforeEach(() => {
  localStorage.clear();
  endSession();
  startSession("admin.jwt");
  jest.spyOn(console, "error").mockImplementation(() => {});
});

afterEach(() => jest.restoreAllMocks());

test("a failed provider read is neutral with Retry, never GCP, and reads no cloud settings", async () => {
  const user = userEvent.setup();
  let reads = 0;
  const { requests } = server(() => {
    reads += 1;
    return reads === 1
      ? { status: 500, json: { detail: "boom" } }
      : { json: { cloud_provider: "aws", has_admin: true, setup_complete: false } };
  });
  render(<SetupWizard mode="resume" onComplete={() => {}} />);
  await toCredentials(user);

  await screen.findByRole("heading", { name: "Cloud Credentials" });
  expect(screen.getByTestId("cloud-provider-unknown")).toHaveTextContent(/couldn't confirm which cloud/);
  expect(screen.queryByText(/GCP/)).not.toBeInTheDocument();
  expect(settingsReads(requests)).toEqual([]);

  await user.click(screen.getByRole("button", { name: "Retry" }));
  await screen.findByRole("heading", { name: "AWS Credentials" });
  await waitFor(() => expect(settingsReads(requests)).toContain("/api/v1/settings/aws"));
  expect(settingsReads(requests)).not.toContain("/api/v1/settings/gcp");
});

test("a status that names no provider is unknown, not GCP", async () => {
  const user = userEvent.setup();
  const { requests } = server(() => ({ json: { has_admin: true, setup_complete: false } }));
  render(<SetupWizard mode="resume" onComplete={() => {}} />);
  await toCredentials(user);

  await screen.findByRole("heading", { name: "Cloud Credentials" });
  expect(screen.queryByRole("button", { name: /save & validate/i })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: /do this later/i })).toBeInTheDocument();
  expect(settingsReads(requests)).toEqual([]);
});

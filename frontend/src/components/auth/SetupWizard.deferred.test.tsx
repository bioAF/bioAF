/**
 * "Do this later" on the Infrastructure step completes setup without a deployment. The view that
 * follows says what the recorded operation state is: deferred when nothing was ever deployed, the
 * saved deployment's state otherwise. It never claims a deployment started, never starts one, and
 * does not poll component status for a deployment that does not exist.
 */
import { render, screen, waitFor } from "@/testing/renderWithProviders";
import userEvent from "@testing-library/user-event";
import { fakeServer, type FakeReply, type RecordedRequest } from "@/testing/fakeServer";

jest.mock("next/navigation", () => ({ useRouter: () => ({ push: jest.fn(), replace: jest.fn() }) }));
jest.mock("@/lib/navigation", () => ({ navigateToLogin: jest.fn() }));

import { SetupWizard } from "./SetupWizard";
import { endSession, startSession } from "@/lib/session";

type Route = [string, FakeReply | ((req: RecordedRequest) => FakeReply)];

const OP = {
  id: 42,
  action: "compute_deploy",
  label: "Compute deployment",
  steps: [],
  accepted_at: "2026-11-22T10:00:00Z",
  started_at: "2026-11-22T10:01:00Z",
};

function server(operation: Record<string, unknown> | null, overrides: Route[] = []) {
  return fakeServer([
    ...overrides,
    ["/api/bootstrap/status", { json: { cloud_provider: "aws", has_admin: true, setup_complete: false } }],
    ["/api/bootstrap/org-settings", { json: { org_name: "Lab North" } }],
    [
      "/api/system-settings",
      { json: { install_metrics: { preference: "enabled", revision: 1, notice_version: "2026-11-15" } } },
    ],
    [
      "/api/v1/settings/aws",
      {
        json: {
          aws_account_id: "043600000001",
          aws_region: "us-west-1",
          aws_app_role_arn: "arn:aws:iam::043600000001:role/bioaf-app",
          aws_bootstrap_role_arn: null,
          org_slug: "north",
          aws_credential_source: "instance_profile",
          aws_credentials_configured: true,
          aws_validation_status: null,
        },
      },
    ],
    ["/api/bootstrap/smtp-settings", { json: { configured: false } }],
    ["/api/components", { json: { components: [] } }],
    ["/api/v1/infrastructure/operations/active", { json: { busy: false, state: null, operation: null, interrupted: [] } }],
    ["/api/v1/infrastructure/operations", { json: { operations: operation ? [operation] : [] } }],
    ["/api/auth/me", { json: { role_name: "admin", permissions: [] } }],
    ["/api/bootstrap/complete", { json: { message: "Setup complete" } }],
  ]);
}

function writes(requests: RecordedRequest[]) {
  return requests.filter((r) => r.method !== "GET").map((r) => `${r.method} ${new URL(r.url, "http://x").pathname}`);
}

const componentReads = (requests: RecordedRequest[]) =>
  requests.filter((r) => r.method === "GET" && new URL(r.url, "http://x").pathname === "/api/components").length;

async function deferInfrastructure(user: ReturnType<typeof userEvent.setup>) {
  await user.click(await screen.findByRole("button", { name: "Review saved setup" }));
  await screen.findByRole("heading", { name: "Organization Name" });
  await user.click(screen.getByRole("button", { name: /save|continue/i }));
  await screen.findByRole("heading", { name: "AWS Credentials" });
  await user.click(await screen.findByRole("button", { name: /^continue$/i }));
  await screen.findByRole("heading", { name: "SMTP Settings" });
  await user.click(screen.getByRole("button", { name: /do this later/i }));
  await screen.findByRole("heading", { name: "Infrastructure" });
  await user.click(screen.getByRole("button", { name: /do this later/i }));
}

beforeEach(() => {
  localStorage.clear();
  endSession();
  startSession("admin.jwt");
});

test("with no deployment, deferral says infrastructure was deferred and starts nothing", async () => {
  const user = userEvent.setup();
  const { requests } = server(null);
  render(<SetupWizard mode="resume" onComplete={() => {}} />);
  await deferInfrastructure(user);

  const deferred = await screen.findByTestId("infrastructure-deferred");
  expect(deferred).toHaveTextContent("Infrastructure setup was deferred");
  expect(deferred).toHaveTextContent("Nothing has been deployed");
  expect(screen.getByRole("link", { name: /Infrastructure/ })).toHaveAttribute("href", "/infrastructure/components");
  expect(screen.queryByRole("heading", { name: "Deploying" })).not.toBeInTheDocument();
  expect(screen.queryByText(/deployment has started/i)).not.toBeInTheDocument();
  expect(screen.queryByText(/turn on automatically/i)).not.toBeInTheDocument();
  expect(writes(requests)).toEqual(["POST /api/bootstrap/complete"]);

  const reads = componentReads(requests);
  await new Promise((r) => setTimeout(r, 50));
  expect(componentReads(requests)).toBe(reads);
  await user.click(screen.getByRole("button", { name: /Continue to Getting Started/i }));
  await screen.findByRole("heading", { name: "Getting Started" });
});

test("with a finished deployment, deferral shows that recorded state, not a new deployment", async () => {
  const user = userEvent.setup();
  const { requests } = server({ ...OP, status: "succeeded" });
  render(<SetupWizard mode="resume" onComplete={() => {}} />);
  await deferInfrastructure(user);

  const recorded = await screen.findByTestId("infrastructure-recorded");
  expect(recorded).toHaveTextContent("The last infrastructure deployment finished");
  expect(screen.queryByText(/deployment has started/i)).not.toBeInTheDocument();
  expect(screen.queryByTestId("infrastructure-deferred")).not.toBeInTheDocument();
  expect(writes(requests)).toEqual(["POST /api/bootstrap/complete"]);
});

test("a deferral whose completion fails stays on Infrastructure with a retry", async () => {
  const user = userEvent.setup();
  const { requests } = server(null, [
    ["/api/bootstrap/complete", { status: 500, json: { detail: "db" } }],
    ["/api/bootstrap/status", { json: { cloud_provider: "aws", has_admin: true, setup_complete: false } }],
  ]);
  jest.spyOn(console, "error").mockImplementation(() => {});
  render(<SetupWizard mode="resume" onComplete={() => {}} />);
  await deferInfrastructure(user);

  await waitFor(() => expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument());
  expect(screen.getByRole("heading", { name: "Infrastructure" })).toBeInTheDocument();
  expect(screen.queryByTestId("infrastructure-deferred")).not.toBeInTheDocument();
  expect(writes(requests).filter((w) => !w.endsWith("/bootstrap/complete"))).toEqual([]);
});

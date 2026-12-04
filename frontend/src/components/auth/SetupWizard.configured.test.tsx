/**
 * Resuming setup with cloud credentials already saved and validated: the credentials step says so,
 * with Continue and an explicit Edit. Continuing unchanged writes and validates nothing. A
 * settings read that fails stays unknown with a retry, never a form of defaults that could be
 * saved over the real settings. The same rules hold for AWS and GCP.
 */
import { render, screen, waitFor } from "@/testing/renderWithProviders";
import userEvent from "@testing-library/user-event";
import { fakeServer, type FakeReply, type RecordedRequest } from "@/testing/fakeServer";

jest.mock("next/navigation", () => ({ useRouter: () => ({ push: jest.fn(), replace: jest.fn() }) }));
jest.mock("@/lib/navigation", () => ({ navigateToLogin: jest.fn() }));

import { SetupWizard } from "./SetupWizard";
import { endSession, startSession } from "@/lib/session";

type Route = [string, FakeReply | ((req: RecordedRequest) => FakeReply)];

const AWS_SAVED = {
  aws_account_id: "043600000001",
  aws_region: "us-west-1",
  aws_app_role_arn: "arn:aws:iam::043600000001:role/bioaf-app",
  aws_bootstrap_role_arn: "arn:aws:iam::043600000001:role/bioaf-bootstrap",
  org_slug: "north",
  aws_credential_source: "instance_profile",
  aws_credentials_configured: true,
  aws_validation_status: '[{"name":"sts","passed":true,"message":"ok"}]',
};

const GCP_SAVED = {
  gcp_project_id: "lab-north",
  gcp_region: "us-central1",
  gcp_zone: "us-central1-a",
  org_slug: "north",
  gcp_credential_source: "vm_default",
  gcp_service_account_email: null,
  gcp_bootstrap_sa_email: "bootstrap@lab-north.iam",
  gcp_credentials_configured: true,
  gcp_validation_status: '[{"name":"auth","passed":true,"message":"ok"}]',
};

function server(cloud: "aws" | "gcp", overrides: Route[] = []) {
  return fakeServer([
    ...overrides,
    ["/api/bootstrap/status", { json: { cloud_provider: cloud, has_admin: true, setup_complete: false } }],
    ["/api/bootstrap/org-settings", { json: { org_name: "Lab North" } }],
    [
      "/api/system-settings",
      { json: { install_metrics: { preference: "enabled", revision: 1, notice_version: "2026-11-15" } } },
    ],
    ["/api/v1/settings/aws/validate", { json: { passed: true, checks: [], account_id: "043600000001" } }],
    ["/api/v1/settings/aws", { json: AWS_SAVED }],
    [
      "/api/v1/settings/gcp/validate",
      { json: { passed: true, checks: [], permission_details: [], app_probe: null, bootstrap_probe: null } },
    ],
    ["/api/v1/settings/gcp", { json: GCP_SAVED }],
    ["/api/bootstrap/smtp-settings", { json: { configured: false } }],
    ["/api/components", { json: { components: [] } }],
    ["/api/v1/infrastructure/operations/active", { json: { busy: false, state: null, operation: null, interrupted: [] } }],
    ["/api/v1/infrastructure/operations", { json: { operations: [] } }],
    ["/api/auth/me", { json: { role_name: "admin", permissions: [] } }],
  ]);
}

function writes(requests: RecordedRequest[]) {
  return requests.filter((r) => r.method !== "GET").map((r) => `${r.method} ${new URL(r.url, "http://x").pathname}`);
}

async function toCredentials(user: ReturnType<typeof userEvent.setup>, heading: string) {
  await user.click(await screen.findByRole("button", { name: "Review saved setup" }));
  await screen.findByRole("heading", { name: "Organization Name" });
  await user.click(screen.getByRole("button", { name: /save|continue/i }));
  await screen.findByRole("heading", { name: heading });
}

beforeEach(() => {
  localStorage.clear();
  endSession();
  startSession("admin.jwt");
});

describe.each([
  ["aws", "AWS Credentials", "043600000001", "us-west-1"],
  ["gcp", "GCP Credentials", "lab-north", "us-central1"],
] as const)("%s", (cloud, heading, identifier, region) => {
  test("saved, validated credentials are shown as configured, and Continue writes nothing", async () => {
    const user = userEvent.setup();
    const { requests } = server(cloud);
    render(<SetupWizard mode="resume" onComplete={() => {}} />);
    await toCredentials(user, heading);

    const configured = await screen.findByTestId("credentials-configured");
    expect(configured).toHaveTextContent("saved and validated");
    expect(configured).toHaveTextContent(identifier);
    expect(configured).toHaveTextContent(region);
    expect(screen.getByRole("button", { name: "Edit" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /save & validate/i })).not.toBeInTheDocument();
    expect(screen.queryByText(/you just ran/)).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Continue" }));
    await screen.findByRole("heading", { name: "SMTP Settings" });
    expect(writes(requests)).toEqual([]);
  });

  test("Edit opens the saved values in the form; a change is saved and validated", async () => {
    const user = userEvent.setup();
    const { requests } = server(cloud);
    render(<SetupWizard mode="resume" onComplete={() => {}} />);
    await toCredentials(user, heading);
    await user.click(await screen.findByRole("button", { name: "Edit" }));

    const field = await screen.findByLabelText(/Organization Slug/);
    expect(field).toHaveValue("north");
    await user.clear(field);
    await user.type(field, "south");
    await user.click(screen.getByRole("button", { name: /save & validate/i }));
    await screen.findByRole("heading", { name: "SMTP Settings" });
    expect(writes(requests)).toEqual([`PUT /api/v1/settings/${cloud}`, `POST /api/v1/settings/${cloud}/validate`]);
  });

  test("an unreadable saved configuration stays unknown with Retry, and nothing can be saved over it", async () => {
    const user = userEvent.setup();
    let reads = 0;
    const { requests } = server(cloud, [
      [
        `/api/v1/settings/${cloud}`,
        (req) => {
          if (req.method !== "GET") return { json: {} };
          reads += 1;
          return reads === 1
            ? { status: 500, json: { detail: "boom" } }
            : { json: cloud === "aws" ? AWS_SAVED : GCP_SAVED };
        },
      ],
    ]);
    jest.spyOn(console, "error").mockImplementation(() => {});
    render(<SetupWizard mode="resume" onComplete={() => {}} />);
    await toCredentials(user, heading);

    expect(await screen.findByText(/saved .* settings couldn.t be loaded/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /save & validate/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Continue" })).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByTestId("credentials-configured")).toHaveTextContent(identifier);
    expect(writes(requests)).toEqual([]);
  });

  test("credentials saved but never validated show the form with Save & Validate", async () => {
    const user = userEvent.setup();
    const unvalidated =
      cloud === "aws"
        ? { ...AWS_SAVED, aws_credentials_configured: false, aws_validation_status: null }
        : { ...GCP_SAVED, gcp_credentials_configured: false, gcp_validation_status: null };
    server(cloud, [[`/api/v1/settings/${cloud}`, { json: unvalidated }]]);
    render(<SetupWizard mode="resume" onComplete={() => {}} />);
    await toCredentials(user, heading);

    await waitFor(() => expect(screen.getByRole("button", { name: /save & validate/i })).toBeInTheDocument());
    expect(screen.queryByTestId("credentials-configured")).not.toBeInTheDocument();
  });
});

/**
 * After a deployment is requested, the Deploying step reports the deployment as the operation owner
 * records it (queued, running, finished, didn't finish), or unknown while it cannot be read: never
 * "has started" on the strength of the wizard's own state. A deploy request whose answer is lost is
 * unknown until the recorded deployments are read; only a refusal the server answered means
 * nothing was created, and a resend after an unknown answer cannot start a second deployment.
 */
import { render, screen, waitFor, within } from "@/testing/renderWithProviders";
import userEvent from "@testing-library/user-event";
import { fakeServer, type FakeReply, type RecordedRequest } from "@/testing/fakeServer";

jest.mock("next/navigation", () => ({ useRouter: () => ({ push: jest.fn(), replace: jest.fn() }) }));
jest.mock("@/lib/navigation", () => ({ navigateToLogin: jest.fn() }));

import { SetupWizard } from "./SetupWizard";
import { endSession, startSession } from "@/lib/session";

type Route = [string, FakeReply | ((req: RecordedRequest) => FakeReply)];

function op(status: string, id = 77) {
  return {
    id,
    action: "compute_deploy",
    label: "Compute deployment",
    status,
    steps: [],
    accepted_at: "2026-12-03T10:00:00Z",
    started_at: status === "accepted" ? null : "2026-12-03T10:01:00Z",
  };
}

function server(overrides: Route[]) {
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
    ["/api/v1/infrastructure/terraform/init", { json: { message: "ok" } }],
    [
      "/api/v1/infrastructure/stack/components",
      {
        json: {
          compute_stack: "kubernetes",
          components: [
            { key: "nextflow", name: "Nextflow", description: ".", category: "pipeline_orchestration", dependencies: [], cost_estimate: "$0", status: "disabled" },
          ],
        },
      },
    ],
    ["/api/components/select-batch", { json: { queued: [] } }],
    ["/api/components", { json: { components: [] } }],
    ["/api/bootstrap/complete", { json: { message: "Setup complete" } }],
    ["/api/v1/infrastructure/operations/active", { json: { busy: false, state: null, operation: null, interrupted: [] } }],
    ["/api/auth/me", { json: { role_name: "admin", permissions: ["infrastructure:deploy"] } }],
  ]);
}

const deployRequests = (requests: RecordedRequest[]) =>
  requests.filter((r) => r.method === "POST" && r.url.includes("/stack/deploy-background"));

function idempotencyKey(req: RecordedRequest): string | undefined {
  const headers = req.headers as Record<string, string>;
  return headers["Idempotency-Key"] ?? headers["idempotency-key"];
}

async function requestDeployment(user: ReturnType<typeof userEvent.setup>) {
  await user.click(await screen.findByRole("button", { name: "Review saved setup" }));
  await screen.findByRole("heading", { name: "Organization Name" });
  await user.click(screen.getByRole("button", { name: /save|continue/i }));
  await screen.findByRole("heading", { name: "AWS Credentials" });
  await user.click(await screen.findByRole("button", { name: /^continue$/i }));
  await screen.findByRole("heading", { name: "SMTP Settings" });
  await user.click(screen.getByRole("button", { name: /do this later/i }));
  await screen.findByRole("heading", { name: "Infrastructure" });
  await user.click(screen.getByRole("button", { name: /set up infrastructure/i }));
  await screen.findByRole("heading", { name: "Select Stack" });
  await user.click(screen.getByRole("button", { name: /Continue with Kubernetes/i }));
  await screen.findByText(/Create cloud infrastructure now\?/i);
  await user.click(screen.getByRole("button", { name: /Create infrastructure/i }));
}

async function toDeploying(user: ReturnType<typeof userEvent.setup>) {
  await requestDeployment(user);
  await screen.findByRole("heading", { name: "Select Components" });
  await user.click(await screen.findByRole("button", { name: /^Continue/i }));
  await screen.findByRole("heading", { name: "Deploying" });
}

beforeEach(() => {
  localStorage.clear();
  endSession();
  startSession("admin.jwt");
  jest.spyOn(console, "error").mockImplementation(() => {});
});

afterEach(() => jest.restoreAllMocks());

test.each([
  ["accepted", /An infrastructure deployment is queued\./],
  ["running", /An infrastructure deployment is running\./],
  ["succeeded", /The last infrastructure deployment finished\./],
  ["failed", /The last infrastructure deployment didn't finish \(Failed\)\./],
  ["interrupted", /didn't finish \(Interrupted\)\./],
  ["recovery_required", /didn't finish \(Needs recovery\)\./],
])("the Deploying step shows the accepted operation's recorded state: %s", async (status, text) => {
  const user = userEvent.setup();
  let reads = 0;
  const { requests } = server([
    ["/api/v1/infrastructure/stack/deploy-background", { json: { message: "Deployment started", operation_id: 77 } }],
    // Read at acceptance (queued), then by the Deploying step in the tested state.
    ["/api/v1/infrastructure/operations/77", () => ({ json: op(reads++ === 0 ? "accepted" : status) })],
    ["/api/v1/infrastructure/operations", { json: { operations: [] } }],
  ]);
  render(<SetupWizard mode="resume" onComplete={() => {}} />);
  await toDeploying(user);

  const state = await screen.findByTestId("deployment-state");
  await waitFor(() => expect(state).toHaveTextContent(text));
  expect(state).not.toHaveTextContent(/has started/);
  if (!["accepted", "running", "succeeded"].includes(status)) {
    expect(screen.getByRole("link", { name: "Infrastructure" })).toHaveAttribute("href", "/infrastructure/components");
  }
  expect(requests.some((r) => r.url.includes("/api/v1/infrastructure/operations/77"))).toBe(true);
});

test("an unreadable operation status is unknown, not a claim that deployment started", async () => {
  const user = userEvent.setup();
  server([
    ["/api/v1/infrastructure/stack/deploy-background", { json: { message: "Deployment started", operation_id: 77 } }],
    ["/api/v1/infrastructure/operations/77", { status: 500, json: { detail: "boom" } }],
    ["/api/v1/infrastructure/operations", { json: { operations: [] } }],
  ]);
  render(<SetupWizard mode="resume" onComplete={() => {}} />);
  await toDeploying(user);

  const state = await screen.findByTestId("deployment-state");
  await waitFor(() => expect(state).toHaveTextContent(/couldn't confirm the infrastructure deployment's status/));
  expect(state).not.toHaveTextContent(/has started|is queued|is running/);
});

test("a deploy answer lost on the way back is settled by its own key", async () => {
  const user = userEvent.setup();
  let posts = 0;
  const { requests } = server([
    [
      "/api/v1/infrastructure/stack/deploy-background",
      () => {
        posts += 1;
        // The server admitted it; the answer never arrives. Sent again with the same key, the
        // server answers with the deployment it admitted for that key.
        if (posts === 1) throw new TypeError("Failed to fetch");
        return { json: { message: "Deployment started", operation_id: 77 } };
      },
    ],
    ["/api/v1/infrastructure/operations/77", { json: op("running") }],
    ["/api/v1/infrastructure/operations", { json: { operations: [] } }],
  ]);
  render(<SetupWizard mode="resume" onComplete={() => {}} />);
  await toDeploying(user);

  const state = await screen.findByTestId("deployment-state");
  await waitFor(() => expect(state).toHaveTextContent(/is running/));
  expect(screen.queryByText(/nothing has been created/)).not.toBeInTheDocument();
  const sent = deployRequests(requests);
  expect(sent).toHaveLength(2);
  expect(idempotencyKey(sent[1])).toBe(idempotencyKey(sent[0]));
});

test("an unknown deploy answer with unreadable history is said, and a resend reuses its key", async () => {
  const user = userEvent.setup();
  let sent = false;
  const { requests } = server([
    [
      "/api/v1/infrastructure/stack/deploy-background",
      () => {
        sent = true;
        return { status: 502, json: { detail: "bad gateway" } };
      },
    ],
    [
      "/api/v1/infrastructure/operations",
      () => (sent ? { status: 500, json: { detail: "boom" } } : { json: { operations: [] } }),
    ],
  ]);
  render(<SetupWizard mode="resume" onComplete={() => {}} />);
  await requestDeployment(user);

  expect(await screen.findByText(/couldn't confirm whether infrastructure deployment started/)).toBeInTheDocument();
  expect(screen.queryByText(/nothing has been created/)).not.toBeInTheDocument();
  expect(screen.getByRole("heading", { name: "Select Stack" })).toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: /Continue with Kubernetes/i }));
  await screen.findByText(/Create cloud infrastructure now\?/i);
  await user.click(screen.getByRole("button", { name: /Create infrastructure/i }));
  // Each press sends the request and, its answer still unknown, once more with the same key.
  await waitFor(() => expect(deployRequests(requests)).toHaveLength(4));
  const keys = deployRequests(requests).map(idempotencyKey);
  expect(keys[0]).toBeTruthy();
  expect(new Set(keys).size).toBe(1);
});

test("a refusal the server answered means nothing was created", async () => {
  const user = userEvent.setup();
  server([
    ["/api/v1/infrastructure/stack/deploy-background", { status: 409, json: { detail: "Another operation is running" } }],
    ["/api/v1/infrastructure/operations", { json: { operations: [] } }],
  ]);
  render(<SetupWizard mode="resume" onComplete={() => {}} />);
  await requestDeployment(user);

  expect(await screen.findByText(/could not be started, so nothing has been created/)).toBeInTheDocument();
});

test("after an unconfirmed deploy, going back never offers a deferral that claims nothing was deployed", async () => {
  const user = userEvent.setup();
  let sent = false;
  server([
    [
      "/api/v1/infrastructure/stack/deploy-background",
      () => {
        sent = true;
        throw new TypeError("Failed to fetch");
      },
    ],
    [
      "/api/v1/infrastructure/operations",
      () => (sent ? { status: 500, json: { detail: "boom" } } : { json: { operations: [] } }),
    ],
  ]);
  render(<SetupWizard mode="resume" onComplete={() => {}} />);
  await requestDeployment(user);
  await screen.findByText(/couldn't confirm whether infrastructure deployment started/);

  await user.click(screen.getByRole("button", { name: "Back" }));
  await screen.findByRole("heading", { name: "Infrastructure" });
  expect(screen.getByTestId("deployment-unconfirmed")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /do this later/i })).not.toBeInTheDocument();
  expect(screen.queryByText(/Nothing has been deployed/)).not.toBeInTheDocument();
});

test("a deploy whose answer was lost but which was recorded as failed is presented as failed", async () => {
  const user = userEvent.setup();
  let posts = 0;
  server([
    [
      "/api/v1/infrastructure/stack/deploy-background",
      () => {
        posts += 1;
        if (posts === 1) throw new TypeError("Failed to fetch");
        return { json: { message: "Deployment started", operation_id: 77 } };
      },
    ],
    ["/api/v1/infrastructure/operations/77", { json: op("failed") }],
    ["/api/v1/infrastructure/operations", { json: { operations: [] } }],
  ]);
  render(<SetupWizard mode="resume" onComplete={() => {}} />);
  await requestDeployment(user);

  expect(await screen.findByText(/didn't finish \(Failed\)/)).toBeInTheDocument();
  expect(screen.queryByText(/couldn't confirm whether/)).not.toBeInTheDocument();
});

test("Check again settles the unconfirmed request with its own key, never from an empty history", async () => {
  const user = userEvent.setup();
  let posts = 0;
  const { requests } = server([
    [
      "/api/v1/infrastructure/stack/deploy-background",
      () => {
        posts += 1;
        // The request is still on its way to admission: its answer (and the automatic resend's) is
        // lost and the history shows nothing yet. Check again, with the same key, gets the answer.
        if (posts <= 2) throw new TypeError("Failed to fetch");
        return { json: { message: "Deployment started", operation_id: 77 } };
      },
    ],
    ["/api/v1/infrastructure/operations/77", { json: op("running") }],
    ["/api/v1/infrastructure/operations", { json: { operations: [] } }],
  ]);
  render(<SetupWizard mode="resume" onComplete={() => {}} />);
  await requestDeployment(user);
  await screen.findByText(/couldn't confirm whether infrastructure deployment started/);
  await user.click(screen.getByRole("button", { name: "Back" }));
  await screen.findByTestId("deployment-unconfirmed");

  await user.click(screen.getByRole("button", { name: "Check again" }));
  await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Check again" }));

  expect(await screen.findByText(/Deployment already in progress/)).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /do this later/i })).not.toBeInTheDocument();
  expect(screen.queryByText(/Nothing has been deployed/)).not.toBeInTheDocument();
  const sent = deployRequests(requests);
  expect(sent).toHaveLength(3);
  expect(new Set(sent.map(idempotencyKey)).size).toBe(1);
  expect(sent[2].body).toBe(sent[0].body);
});

test("a refusal of a re-send keeps the original request unconfirmed", async () => {
  const user = userEvent.setup();
  let posts = 0;
  server([
    [
      "/api/v1/infrastructure/stack/deploy-background",
      () => {
        posts += 1;
        if (posts <= 2) throw new TypeError("Failed to fetch");
        return { status: 409, json: { detail: "Another operation is running" } };
      },
    ],
    ["/api/v1/infrastructure/operations", { json: { operations: [] } }],
  ]);
  render(<SetupWizard mode="resume" onComplete={() => {}} />);
  await requestDeployment(user);
  await screen.findByText(/couldn't confirm whether infrastructure deployment started/);
  await user.click(screen.getByRole("button", { name: "Back" }));
  await user.click(await screen.findByRole("button", { name: "Check again" }));
  await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Check again" }));

  // The original request could still be admitted: only an answer to its own key settles it.
  expect(await screen.findByText(/This attempt was refused/)).toBeInTheDocument();
  expect(screen.queryByText(/nothing has been created/)).not.toBeInTheDocument();
  expect(screen.getByTestId("deployment-unconfirmed")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /do this later/i })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Check again" })).toBeInTheDocument();
});

test("another administrator's deployment never settles this request", async () => {
  const user = userEvent.setup();
  let sent = false;
  server([
    [
      "/api/v1/infrastructure/stack/deploy-background",
      () => {
        sent = true;
        throw new TypeError("Failed to fetch");
      },
    ],
    // Someone else's failed deployment is now the latest one recorded.
    ["/api/v1/infrastructure/operations/91", { json: op("failed", 91) }],
    ["/api/v1/infrastructure/operations", () => ({ json: { operations: sent ? [op("failed", 91)] : [] } })],
  ]);
  render(<SetupWizard mode="resume" onComplete={() => {}} />);
  await requestDeployment(user);

  expect(await screen.findByText(/couldn't confirm whether infrastructure deployment started/)).toBeInTheDocument();
  expect(screen.queryByText(/didn't finish/)).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Back" }));
  expect(await screen.findByTestId("deployment-unconfirmed")).toBeInTheDocument();
});

test("a replayed operation that already failed shows its failure and retry guidance, not 'in progress'", async () => {
  const user = userEvent.setup();
  let posts = 0;
  server([
    [
      "/api/v1/infrastructure/stack/deploy-background",
      () => {
        posts += 1;
        if (posts <= 2) throw new TypeError("Failed to fetch");
        return { json: { message: "Deployment started", operation_id: 77 } };
      },
    ],
    ["/api/v1/infrastructure/operations/77", { json: op("failed") }],
    ["/api/v1/infrastructure/operations", { json: { operations: [] } }],
  ]);
  render(<SetupWizard mode="resume" onComplete={() => {}} />);
  await requestDeployment(user);
  await screen.findByText(/couldn't confirm whether infrastructure deployment started/);
  await user.click(screen.getByRole("button", { name: "Back" }));
  await user.click(await screen.findByRole("button", { name: "Check again" }));
  await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Check again" }));

  expect(await screen.findByText(/The last deployment didn't finish/)).toBeInTheDocument();
  expect(screen.queryByText(/Deployment already in progress/)).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: /Retry deployment/i })).toBeInTheDocument();
});

test("a later attempt whose Terraform initialization would fail never discards the unresolved request", async () => {
  const user = userEvent.setup();
  let inits = 0;
  const { requests } = server([
    [
      "/api/v1/infrastructure/terraform/init",
      () => (++inits === 1 ? { json: { message: "ok" } } : { status: 500, json: { detail: "init failed" } }),
    ],
    [
      "/api/v1/infrastructure/stack/deploy-background",
      () => {
        throw new TypeError("Failed to fetch");
      },
    ],
    ["/api/v1/infrastructure/operations", { json: { operations: [] } }],
  ]);
  render(<SetupWizard mode="resume" onComplete={() => {}} />);
  await requestDeployment(user);
  await screen.findByText(/couldn't confirm whether infrastructure deployment started/);

  await user.click(screen.getByRole("button", { name: /Continue with Kubernetes/i }));
  await user.click(await screen.findByRole("button", { name: /Create infrastructure/i }));
  await waitFor(() => expect(deployRequests(requests)).toHaveLength(4));
  expect(inits).toBe(1);
  expect(new Set(deployRequests(requests).map(idempotencyKey)).size).toBe(1);

  await user.click(screen.getByRole("button", { name: "Back" }));
  await user.click(await screen.findByRole("button", { name: "Check again" }));
  await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Check again" }));
  await waitFor(() => expect(deployRequests(requests)).toHaveLength(5));
  expect(new Set(deployRequests(requests).map(idempotencyKey)).size).toBe(1);
});

test("while a request is unconfirmed, recent deployments open in the operation viewer inside setup", async () => {
  const user = userEvent.setup();
  let sent = false;
  const { requests } = server([
    [
      "/api/v1/infrastructure/stack/deploy-background",
      () => {
        sent = true;
        throw new TypeError("Failed to fetch");
      },
    ],
    ["/api/v1/infrastructure/operations/91", { json: op("failed", 91) }],
    ["/api/v1/infrastructure/operations", () => ({ json: { operations: sent ? [op("failed", 91)] : [] } })],
  ]);
  render(<SetupWizard mode="resume" onComplete={() => {}} />);
  await requestDeployment(user);
  await screen.findByText(/Go Back to review recent deployments/);
  expect(screen.queryByText(/check Infrastructure/i)).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Back" }));

  const recent = await screen.findByTestId("recent-deployments");
  await waitFor(() => expect(recent).toHaveTextContent(/Failed/));
  await user.click(within(recent).getByRole("button", { name: "View details" }));

  expect(await screen.findByRole("dialog")).toBeInTheDocument();
  expect(requests.some((r) => r.url.includes("/api/v1/infrastructure/operations/91"))).toBe(true);
  // Viewing history never settles the request.
  expect(screen.getByTestId("deployment-unconfirmed")).toBeInTheDocument();
});

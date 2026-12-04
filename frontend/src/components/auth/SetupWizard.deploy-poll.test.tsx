/**
 * The Deploying step polls component status every 8 s while it is the current step:
 * reads never overlap, leaving the step stops the poll and drops a read in flight, and a failed
 * read is said rather than swallowed.
 */
import { render, screen, waitFor, act } from "@/testing/renderWithProviders";
import userEvent from "@testing-library/user-event";

const mockFetch = jest.fn();
const mockApiPost = jest.fn();
const mockApiGet = jest.fn();
jest.mock("@/lib/api", () => ({
  api: {
    post: (...args: unknown[]) => mockApiPost(...args),
    put: jest.fn(),
    // A GCP install: the bootstrap status names its cloud (setup never assumes one).
    get: (...args: unknown[]) =>
      String(args[0]).includes("/api/bootstrap/status")
        ? Promise.resolve({ cloud_provider: "gcp" })
        : mockApiGet(...args),
  },
}));
jest.mock("@/lib/auth", () => ({ setToken: jest.fn(), isAuthenticated: jest.fn(() => false) }));

import { SetupWizard } from "./SetupWizard";

type Pending = { resolve: (v: unknown) => void; reject: (e: unknown) => void };
let componentReads: Pending[];
const realFetch = global.fetch;

function respond(body: unknown) {
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) });
}

beforeEach(() => {
  componentReads = [];
  mockFetch.mockReset();
  mockApiPost.mockReset();
  mockApiGet.mockReset();
  global.fetch = mockFetch as unknown as typeof fetch;
  mockApiPost.mockImplementation((url: string) =>
    Promise.resolve(url.endsWith("/validate") ? { passed: true, checks: [], permission_details: [] } : {}),
  );
  mockApiGet.mockImplementation((url: string) => {
    if (url === "/api/components") {
      return new Promise((resolve, reject) => componentReads.push({ resolve, reject }));
    }
    if (url.includes("/api/v1/infrastructure/stack/components")) {
      return Promise.resolve({
        compute_stack: "kubernetes",
        components: [
          { key: "nextflow", name: "Nextflow", description: ".", category: "pipeline_orchestration", dependencies: [], cost_estimate: "$0", status: "disabled", configurable: false },
        ],
      });
    }
    return Promise.resolve({});
  });
  jest.spyOn(console, "error").mockImplementation(() => {});
});

afterEach(() => {
  global.fetch = realFetch;
  jest.useRealTimers();
  jest.restoreAllMocks();
});

/**
 * Setup code, admin, organization, validated credentials, then the real deploy path (Set up
 * infrastructure, confirm, Select Components) lands on Deploying. ("Do this later" no longer does:
 * a deferral starts nothing, so it does not show or poll a deployment.)
 */
async function toDeployingStep() {
  const user = userEvent.setup({ advanceTimers: jest.advanceTimersByTime });
  render(<SetupWizard onComplete={jest.fn()} />);
  mockFetch.mockImplementationOnce(() => respond({ setup_token: "setup.tok" }));
  await user.type(screen.getByPlaceholderText("Enter 6-character code"), "ABC123");
  await user.click(screen.getByRole("button", { name: /verify/i }));
  await screen.findByRole("heading", { name: "Create Admin Account" });
  mockFetch.mockImplementationOnce(() => respond({ access_token: "admin.jwt", token_type: "bearer" }));
  await user.type(screen.getByLabelText(/name/i), "Admin");
  await user.type(screen.getByLabelText(/email/i), "admin@test.com");
  await user.type(screen.getByLabelText(/^password$/i), "password123");
  await user.type(screen.getByLabelText(/confirm password/i), "password123");
  await user.click(screen.getByRole("button", { name: /create admin/i }));
  await screen.findByRole("heading", { name: "Organization Name" });
  await user.type(screen.getByLabelText(/organization name/i), "Acme Bio");
  await user.click(screen.getByRole("radio", { name: "Do not share" }));
  await user.click(screen.getByRole("button", { name: /save organization/i }));
  await screen.findByRole("heading", { name: "GCP Credentials" });
  await user.type(screen.getByLabelText("GCP Project ID"), "proj");
  await user.click(screen.getByRole("button", { name: "Save & Validate" }));
  await screen.findByRole("heading", { name: "SMTP Settings" });
  await user.click(screen.getByRole("button", { name: /do this later/i }));
  await screen.findByRole("heading", { name: "Infrastructure" });
  await user.click(screen.getByRole("button", { name: /set up infrastructure/i }));
  await screen.findByRole("heading", { name: "Select Stack" });
  await user.click(screen.getByRole("button", { name: /Continue with Kubernetes/i }));
  await screen.findByText(/Create cloud infrastructure now\?/i);
  await user.click(screen.getByRole("button", { name: /Create infrastructure/i }));
  await screen.findByRole("heading", { name: "Select Components" });
  await user.click(await screen.findByRole("button", { name: /Continue/i }));
  await screen.findByRole("heading", { name: "Deploying" });
  return user;
}

async function tick(ms: number) {
  await act(async () => {
    jest.advanceTimersByTime(ms);
  });
}

async function settle(fn: () => void) {
  await act(async () => {
    fn();
    await Promise.resolve();
  });
}

test("component status reads never overlap and stop when the step is left", async () => {
  jest.useFakeTimers();
  const user = await toDeployingStep();
  await waitFor(() => expect(componentReads.length).toBe(1));

  await tick(60_000);
  expect(componentReads.length).toBe(1);

  await settle(() => componentReads[0].resolve({ components: [] }));
  await tick(8_000);
  expect(componentReads.length).toBe(2);

  await user.click(screen.getByRole("button", { name: /Continue to Getting Started/i }));
  await settle(() => componentReads[1].resolve({ components: [] }));
  await tick(60_000);
  expect(componentReads.length).toBe(2);
});

test("a failed component status read is said, and the next read recovers", async () => {
  jest.useFakeTimers();
  await toDeployingStep();
  await waitFor(() => expect(componentReads.length).toBe(1));

  await settle(() => componentReads[0].reject(new Error("502")));
  expect(screen.getByTestId("deploy-status-unavailable")).toBeInTheDocument();

  await tick(8_000);
  await settle(() => componentReads[1].resolve({ components: [] }));
  expect(screen.queryByTestId("deploy-status-unavailable")).not.toBeInTheDocument();
});

test("the statuses shown are the current read's; a failed refresh keeps them, marked unavailable", async () => {
  jest.useFakeTimers();
  await toDeployingStep();
  await waitFor(() => expect(componentReads.length).toBe(1));

  await settle(() =>
    componentReads[0].resolve({
      components: [
        { key: "jupyterhub", name: "JupyterHub", status: "provisioning" },
        { key: "rstudio", name: "RStudio", status: "enabled" },
      ],
    }),
  );
  expect(screen.getByTestId("deploy-status-jupyterhub")).toHaveTextContent(/Building/);
  // Only the selected components are listed.
  expect(screen.queryByTestId("deploy-status-rstudio")).not.toBeInTheDocument();

  await tick(8_000);
  await settle(() => componentReads[1].reject(new Error("502")));
  expect(screen.getByTestId("deploy-status-jupyterhub")).toHaveTextContent(/Building/);
  expect(screen.getByTestId("deploy-status-unavailable")).toBeInTheDocument();

  await tick(8_000);
  await settle(() =>
    componentReads[2].resolve({ components: [{ key: "jupyterhub", name: "JupyterHub", status: "enabled" }] }),
  );
  expect(screen.getByTestId("deploy-status-jupyterhub")).toHaveTextContent(/Ready/);
});

test("the component status read carries a cancellation signal", async () => {
  jest.useFakeTimers();
  await toDeployingStep();
  await waitFor(() => expect(componentReads.length).toBe(1));
  const call = mockApiGet.mock.calls.find(([url]) => url === "/api/components")!;
  expect(call[1]?.signal).toBeInstanceOf(AbortSignal);
});

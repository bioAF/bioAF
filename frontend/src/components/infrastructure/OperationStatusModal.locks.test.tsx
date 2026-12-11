/**
 * Recovering an operation that holds a Terraform state lock.
 *
 * Recording that Terraform stopped and releasing the state lock are separate results: the popup lists each
 * lock bioAF has not released with its next step, shows the lock as stored now, and sends a lock bioAF
 * cannot attribute to the operation only when the administrator ticks that exact lock.
 */
import { render, screen, waitFor } from "@/testing/renderWithProviders";
import userEvent from "@testing-library/user-event";
import { fakeServer, type FakeReply, type RecordedRequest } from "@/testing/fakeServer";

jest.mock("next/navigation", () => ({ useRouter: () => ({ push: jest.fn(), replace: jest.fn() }) }));
jest.mock("@/lib/navigation", () => ({ navigateToLogin: jest.fn() }));

import { OperationStatusModal } from "./OperationStatusModal";
import { endSession, startSession } from "@/lib/session";

type Route = [string, FakeReply | ((req: RecordedRequest) => FakeReply)];

const OP = {
  id: 7,
  action: "compute_deploy",
  label: "Compute deployment",
  status: "recovery_required",
  error_category: "terraform_lock_pending",
  message:
    "The Terraform process was recorded as stopped, but a Terraform state lock is not released yet: bioAF is not " +
    "allowed to delete the lock.",
  steps: [],
  accepted_at: "2026-12-11T10:00:00Z",
  recovered_at: "2026-12-11T10:30:00Z",
  terraform_locks: [
    {
      module: "compute",
      outcome: "release_denied",
      next_action: "bioAF is not allowed to delete the lock. Check the application's access to the state bucket.",
    },
  ],
};

const LOCKS = {
  locks: [
    {
      module: "compute",
      backend: "gcp:bioaf-tfstate/compute/default.tflock",
      claim: { status: "held", outcome: "release_denied", lock_id: "11111111-2222-4333-8444-555555555555" },
      observed: {
        state: "valid",
        lock_id: "11111111-2222-4333-8444-555555555555",
        unlock_id: "1700000000000001",
        operation: "OperationTypeApply",
        created: "2026-12-11T10:05:00.000000Z",
        version: "generation:1700000000000001",
      },
      claimed_by_this_operation: true,
      reviewable: false,
      next_action: null,
    },
    {
      module: "storage",
      backend: "gcp:bioaf-tfstate/storage/default.tflock",
      claim: null,
      observed: {
        state: "valid",
        lock_id: "tf-held",
        unlock_id: "1700000000000009",
        operation: "OperationTypeApply",
        created: "2026-12-01T09:00:00.000000Z",
        version: "generation:1700000000000009",
      },
      claimed_by_this_operation: false,
      reviewable: true,
      next_action: null,
    },
  ],
};

function server(permissions: string[], routes: Route[] = []) {
  return fakeServer([
    ...routes,
    [
      "/api/auth/me",
      { json: { role_name: "admin", permissions: permissions.map((action) => ({ resource: "infrastructure", action })) } },
    ],
    ["/api/v1/infrastructure/operations/7/locks", { json: LOCKS }],
    ["/api/v1/infrastructure/operations/7", { json: OP }],
  ]);
}

beforeEach(() => {
  endSession();
  startSession("admin.jwt");
});

function open() {
  render(<OperationStatusModal operationId={7} openedFromBanner={false} onClose={jest.fn()} onSettled={jest.fn()} />);
}

test("each unreleased lock is listed with its next step", async () => {
  server(["configure", "deploy", "view"]);
  open();

  expect(await screen.findByText(/Terraform state locks not released/i)).toBeInTheDocument();
  expect(screen.getByText(/Check the application's access to the state bucket/)).toBeInTheDocument();
  expect(await screen.findByText("gcp:bioaf-tfstate/compute/default.tflock")).toBeInTheDocument();
  expect(screen.getByText(/^Lock taken by this operation/)).toBeInTheDocument();
});

test("a lock bioAF cannot attribute is released only when the administrator ticks it", async () => {
  const user = userEvent.setup();
  const { requests } = server(["configure", "deploy", "view"], [
    ["/api/v1/infrastructure/operations/7/recover", { json: { ...OP, status: "interrupted", terraform_locks: [] } }],
  ]);
  open();

  await user.type(await screen.findByLabelText(/Reason/), "old container checked");
  await user.click(screen.getByLabelText(/no longer running/));
  await user.click(screen.getByRole("button", { name: "Mark as recovered" }));
  await waitFor(() => expect(requests.some((r) => r.url.endsWith("/recover"))).toBe(true));
  const first = JSON.parse(String(requests.find((r) => r.url.endsWith("/recover"))!.body));
  expect(first.release_locks).toBeUndefined();

  await user.click(screen.getByLabelText(/lock tf-held belongs to this operation/i));
  await user.click(screen.getByRole("button", { name: "Mark as recovered" }));
  await waitFor(() => expect(requests.filter((r) => r.url.endsWith("/recover"))).toHaveLength(2));
  const second = JSON.parse(String(requests.filter((r) => r.url.endsWith("/recover"))[1].body));
  expect(second.release_locks).toEqual([
    { module: "storage", version: "generation:1700000000000009", lock_id: "tf-held" },
  ]);
});

test("without configure permission nothing is inspected or recovered", async () => {
  const { requests } = server(["deploy", "view"]);
  open();

  expect(await screen.findByText(/Terraform state locks not released/i)).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Mark as recovered" })).not.toBeInTheDocument();
  expect(requests.some((r) => r.url.includes("/locks"))).toBe(false);
});

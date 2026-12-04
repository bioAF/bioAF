/**
 * Bringing a second user in without SMTP uses the existing controls: Invite, Set Password
 * Manually, Activate. The new account appears without a reload, and each message says what is
 * still needed rather than implying the user can already sign in.
 */
import { render, screen, waitFor, fireEvent } from "@/testing/renderWithProviders";
import UsersPage from "./page";

jest.mock("@/lib/auth", () => ({
  isAuthenticated: () => true,
  getCurrentUser: () => ({ id: 1, sub: "1", email: "admin@test.com", role_name: "admin" }),
  getToken: () => "t",
}));
// One router for the whole test, as in the app: a new object per render would re-run the page's
// load effect and hide a missing refresh.
const mockRouter = { push: jest.fn() };
jest.mock("next/navigation", () => ({
  useRouter: () => mockRouter,
  usePathname: () => "/settings/users",
  useSearchParams: () => new URLSearchParams(),
}));
const canAccess = jest.fn();
jest.mock("@/hooks/usePermissions", () => ({
  usePermissions: () => ({ canAccess, hasPermission: canAccess, loading: false, roleName: "admin" }),
}));
jest.mock("@/lib/api", () => {
  class ApiError extends Error {}
  return { api: { get: jest.fn(), post: jest.fn(), patch: jest.fn(), delete: jest.fn() }, ApiError };
});

import { api } from "@/lib/api";
const mockGet = api.get as jest.Mock;
const mockPost = api.post as jest.Mock;

const user = (id: number, email: string, status: string) => ({
  id, email, name: null, role_id: 2, role_name: "viewer", status, organization_id: 1, last_login: null,
  session_credentials_configured: false, created_at: "2026-01-01T00:00:00Z",
});
const ROLES = [{ id: 2, name: "viewer", description: null, organization_id: 1, is_system: true, permissions: [], created_at: "" }];

let users: unknown[];
function serve() {
  mockGet.mockImplementation((url: string) => {
    if (url.startsWith("/api/access-logs/never-logged-in")) return Promise.resolve({ users: [] });
    if (url.startsWith("/api/users")) return Promise.resolve({ users, total: users.length });
    if (url.startsWith("/api/roles")) return Promise.resolve({ roles: ROLES, total: 1 });
    if (url.startsWith("/api/bootstrap/status")) return Promise.resolve({ setup_complete: true, smtp_configured: false });
    return Promise.resolve({});
  });
}

beforeEach(() => {
  mockGet.mockReset();
  mockPost.mockReset();
  canAccess.mockReturnValue(true);
  users = [user(1, "admin@test.com", "active")];
  serve();
});

test("an invited account appears in the list without a reload", async () => {
  render(<UsersPage />);
  await screen.findByText("admin@test.com");
  mockPost.mockImplementation(async () => {
    users = [...users, user(9, "second@test.com", "invited")];
    return { ...user(9, "second@test.com", "invited"), invitation_email: "not_configured" };
  });

  fireEvent.click(screen.getByRole("button", { name: /Invite/ }));
  fireEvent.change(await screen.findByPlaceholderText("Email address"), { target: { value: "second@test.com" } });
  fireEvent.click(screen.getByRole("button", { name: "Invite" }));

  await waitFor(() => expect(screen.getByRole("cell", { name: "second@test.com" })).toBeInTheDocument());
});

test("setting a password on an invited account says it still needs Activate", async () => {
  users = [user(9, "second@test.com", "invited")];
  mockPost.mockResolvedValue({ message: "Temporary password set" });
  render(<UsersPage />);
  fireEvent.click(await screen.findByText("second@test.com"));
  fireEvent.click(await screen.findByRole("button", { name: "Set Password Manually" }));
  fireEvent.change(await screen.findByPlaceholderText(/password/i), { target: { value: "Handed-over-1" } });
  fireEvent.click(screen.getByRole("button", { name: /Set Password$/ }));

  await waitFor(() =>
    expect(mockPost).toHaveBeenCalledWith("/api/users/9/admin-reset-password", {
      mode: "temporary",
      temporary_password: "Handed-over-1",
    }),
  );
  const message = await screen.findByText(/Password set for second@test.com/);
  expect(message).toHaveTextContent("Activate");
  expect(message).toHaveTextContent("before they can sign in");
});

test("without SMTP, the Activate confirmation points to Set Password Manually, not a reset email", async () => {
  users = [user(9, "second@test.com", "invited")];
  render(<UsersPage />);
  fireEvent.click(await screen.findByText("second@test.com"));
  fireEvent.click(await screen.findByRole("button", { name: "Activate" }));

  const message = await screen.findByText(/without accepting their invitation/);
  expect(message).toHaveTextContent("Set Password Manually");
  expect(message).not.toHaveTextContent("password reset");
});

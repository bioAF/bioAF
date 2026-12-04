import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { InviteForm } from "@/components/auth/InviteForm";

const mockApiPost = jest.fn();
jest.mock("@/lib/api", () => ({
  api: { post: (...args: unknown[]) => mockApiPost(...args) },
}));

const mockRoles = [
  { id: 1, name: "admin", description: null, organization_id: 1, is_system: true, permissions: [], created_at: "" },
  { id: 2, name: "comp_bio", description: null, organization_id: 1, is_system: true, permissions: [], created_at: "" },
  { id: 3, name: "bench", description: null, organization_id: 1, is_system: true, permissions: [], created_at: "" },
  { id: 4, name: "viewer", description: null, organization_id: 1, is_system: true, permissions: [], created_at: "" },
];

describe("InviteForm", () => {
  beforeEach(() => {
    mockApiPost.mockReset();
  });

  it("renders email input, role selector, and invite button", () => {
    render(<InviteForm roles={mockRoles} />);
    expect(screen.getByPlaceholderText("Email address")).toBeInTheDocument();
    expect(screen.getByRole("combobox")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Invite" })).toBeInTheDocument();
  });

  it("renders all four role options", () => {
    render(<InviteForm roles={mockRoles} />);
    const select = screen.getByRole("combobox");
    expect(select).toContainHTML("admin");
    expect(select).toContainHTML("comp_bio");
    expect(select).toContainHTML("bench");
    expect(select).toContainHTML("viewer");
  });

  it("calls POST /api/users with email and selected role_id on invite", async () => {
    mockApiPost.mockResolvedValue({});
    render(<InviteForm roles={mockRoles} />);

    fireEvent.change(screen.getByPlaceholderText("Email address"), {
      target: { value: "alice@bioaf.org" },
    });
    fireEvent.change(screen.getByRole("combobox"), {
      target: { value: "bench" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Invite" }));

    await waitFor(() => {
      expect(mockApiPost).toHaveBeenCalledWith("/api/users", {
        email: "alice@bioaf.org",
        role_id: 3,
      });
    });
  });

  it("shows invited email in results list after successful invite", async () => {
    mockApiPost.mockResolvedValue({});
    render(<InviteForm roles={mockRoles} />);

    fireEvent.change(screen.getByPlaceholderText("Email address"), {
      target: { value: "alice@bioaf.org" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Invite" }));

    await waitFor(() => {
      expect(screen.getByText(/alice@bioaf.org/)).toBeInTheDocument();
      expect(screen.getByText(/invited/)).toBeInTheDocument();
    });
  });

  it("shows error message on invite failure", async () => {
    mockApiPost.mockRejectedValue(new Error("User already exists"));
    render(<InviteForm roles={mockRoles} />);

    fireEvent.change(screen.getByPlaceholderText("Email address"), {
      target: { value: "exists@bioaf.org" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Invite" }));

    await waitFor(() => {
      expect(screen.getByText("User already exists")).toBeInTheDocument();
    });
  });

  it("calls bulk invite endpoint with parsed emails", async () => {
    mockApiPost.mockResolvedValue({ results: [{ email: "a@b.com", status: "invited" }] });
    render(<InviteForm roles={mockRoles} />);

    fireEvent.change(screen.getByLabelText(/Bulk invite/i), {
      target: { value: "a@b.com\nb@c.com" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Bulk Invite" }));

    await waitFor(() => {
      expect(mockApiPost).toHaveBeenCalledWith(
        "/api/users/bulk-invite",
        expect.objectContaining({
          invites: expect.arrayContaining([
            { email: "a@b.com", role_id: 2 },
            { email: "b@c.com", role_id: 2 },
          ]),
        })
      );
    });
  });

  describe("reports the account and the invitation email separately", () => {
    async function inviteAlice(response: unknown) {
      mockApiPost.mockResolvedValue(response);
      const onInvited = jest.fn();
      render(<InviteForm roles={mockRoles} onInvited={onInvited} />);
      fireEvent.change(screen.getByPlaceholderText("Email address"), { target: { value: "alice@bioaf.org" } });
      fireEvent.click(screen.getByRole("button", { name: "Invite" }));
      await waitFor(() => expect(onInvited).toHaveBeenCalledTimes(1));
      return onInvited;
    }

    it("without SMTP, says no email was sent and names the existing next steps", async () => {
      await inviteAlice({ id: 7, email: "alice@bioaf.org", status: "invited", invitation_email: "not_configured" });
      const line = screen.getByText(/alice@bioaf.org/);
      expect(line).toHaveTextContent("Account created");
      expect(line).toHaveTextContent("no invitation email was sent");
      expect(line).toHaveTextContent("Set Password Manually");
      expect(line).toHaveTextContent("Activate");
      expect(line).not.toHaveTextContent(/email sent/i);
    });

    it("with SMTP, says the invitation email was sent", async () => {
      await inviteAlice({ id: 7, email: "alice@bioaf.org", status: "invited", invitation_email: "sent" });
      expect(screen.getByText(/alice@bioaf.org/)).toHaveTextContent("invitation email sent");
    });

    it("when the send fails, says so without claiming delivery", async () => {
      await inviteAlice({ id: 7, email: "alice@bioaf.org", status: "invited", invitation_email: "failed" });
      const line = screen.getByText(/alice@bioaf.org/);
      expect(line).toHaveTextContent("could not be sent");
      expect(line).toHaveTextContent("Set Password Manually");
    });

    it("tells the page to refresh after a bulk invite creates accounts", async () => {
      mockApiPost.mockResolvedValue({
        results: [
          { email: "a@b.com", status: "invited", user_id: 5, invitation_email: "not_configured" },
          { email: "c@d.com", status: "already_exists" },
        ],
        total_invited: 1,
      });
      const onInvited = jest.fn();
      render(<InviteForm roles={mockRoles} onInvited={onInvited} />);
      fireEvent.change(screen.getByLabelText(/Bulk invite/i), { target: { value: "a@b.com, c@d.com" } });
      fireEvent.click(screen.getByRole("button", { name: "Bulk Invite" }));

      await waitFor(() => expect(onInvited).toHaveBeenCalledTimes(1));
      expect(screen.getByText(/a@b.com/)).toHaveTextContent("no invitation email was sent");
      expect(screen.getByText(/c@d.com/)).toHaveTextContent("already exists");
    });

    it("does not refresh when the invite failed", async () => {
      mockApiPost.mockRejectedValue(new Error("User already exists"));
      const onInvited = jest.fn();
      render(<InviteForm roles={mockRoles} onInvited={onInvited} />);
      fireEvent.change(screen.getByPlaceholderText("Email address"), { target: { value: "x@y.com" } });
      fireEvent.click(screen.getByRole("button", { name: "Invite" }));
      await screen.findByText("User already exists");
      expect(onInvited).not.toHaveBeenCalled();
    });
  });
});

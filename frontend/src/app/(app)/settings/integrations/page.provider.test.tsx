/**
 * The Integrations page's cloud tab follows the install's provider. While the provider is unknown
 * (still being read, or the read failed) the tab is a neutral "Cloud" tab: neither provider's
 * settings are shown or read, and a failed read can be retried.
 */
import { render, screen } from "@/testing/renderWithProviders";
import userEvent from "@testing-library/user-event";

const mockStack = jest.fn();
jest.mock("@/hooks/useStackOptions", () => ({ useStackOptions: () => mockStack() }));
jest.mock("@/components/settings/GcpSettingsContent", () => ({ GcpSettingsContent: () => <div>gcp settings</div> }));
jest.mock("@/components/settings/AwsSettingsContent", () => ({ AwsSettingsContent: () => <div>aws settings</div> }));
jest.mock("@/components/settings/SmtpSettingsContent", () => ({ SmtpSettingsContent: () => <div>smtp</div> }));
jest.mock("@/components/settings/SlackSettingsContent", () => ({ SlackSettingsContent: () => <div>slack</div> }));
jest.mock("@/components/settings/LlmSettingsContent", () => ({ LlmSettingsContent: () => <div>llms</div> }));

import IntegrationsPage from "./page";

function stack(cloudProvider: string | null, providerFailed = false, retry = jest.fn()) {
  mockStack.mockReturnValue({ cloudProvider, providerKnown: cloudProvider !== null, providerFailed, retry, options: [], kubernetesOption: null, loading: false });
  return retry;
}

test("a failed provider read shows a neutral Cloud tab with Retry, and no provider's settings", async () => {
  const retry = stack(null, true);
  render(<IntegrationsPage />);

  expect(screen.getByRole("button", { name: "Cloud" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "GCP" })).not.toBeInTheDocument();
  expect(screen.getByTestId("cloud-provider-unknown")).toHaveTextContent(/couldn't confirm which cloud/);
  expect(screen.queryByText(/gcp settings|aws settings/)).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(retry).toHaveBeenCalled();
});

test("while the provider is being read the Cloud tab says so", () => {
  stack(null, false);
  render(<IntegrationsPage />);
  expect(screen.getByTestId("cloud-provider-unknown")).toHaveTextContent(/Checking which cloud/);
});

test.each([
  ["aws", "AWS", "aws settings"],
  ["gcp", "GCP", "gcp settings"],
])("a known %s install shows its own tab and settings", (provider, label, content) => {
  stack(provider);
  render(<IntegrationsPage />);
  expect(screen.getByRole("button", { name: label })).toBeInTheDocument();
  expect(screen.getByText(content)).toBeInTheDocument();
});

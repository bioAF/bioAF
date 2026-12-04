/**
 * The saved cloud settings must be known before the credentials step can save: while they are
 * being read, or when the read failed, the form's values are defaults, not the installation's. One
 * decision serves both clouds and every setup mode, and the hooks refuse a save before any request.
 */
import { act, renderHook, waitFor } from "@testing-library/react";
import { render, screen } from "@/testing/renderWithProviders";

const mockGet = jest.fn();
const mockPut = jest.fn();
const mockPost = jest.fn();
jest.mock("@/lib/api", () => ({
  api: {
    get: (...args: unknown[]) => mockGet(...args),
    put: (...args: unknown[]) => mockPut(...args),
    post: (...args: unknown[]) => mockPost(...args),
  },
}));

import { SETTINGS_NOT_READ, useAwsCredentials, useGcpCredentials, type SettingsRead } from "./useCloudCredentials";
import { AwsCredentialsStep } from "./AwsCredentialsStep";
import { GcpCredentialsStep } from "./GcpCredentialsStep";

beforeEach(() => {
  mockGet.mockReset();
  mockPut.mockReset().mockResolvedValue({});
  mockPost.mockReset().mockResolvedValue({ passed: true, checks: [] });
  jest.spyOn(console, "error").mockImplementation(() => {});
});

afterEach(() => jest.restoreAllMocks());

type Gate = { settingsRead: SettingsRead; saveAndValidate: () => Promise<boolean> };
const hooks: Array<[string, () => Gate]> = [
  ["gcp", () => useGcpCredentials("setup:gcp")],
  ["aws", () => useAwsCredentials("setup:aws")],
];

describe.each(hooks)("%s credentials hook", (_cloud, useHook) => {
  test("refuses to save while the saved settings are still being read", async () => {
    mockGet.mockReturnValue(new Promise(() => {}));
    const { result } = renderHook(useHook);

    expect(result.current.settingsRead.loading).toBe(true);
    await expect(act(() => result.current.saveAndValidate())).rejects.toThrow(SETTINGS_NOT_READ);
    expect(mockPut).not.toHaveBeenCalled();
    expect(mockPost).not.toHaveBeenCalled();
  });

  test("refuses to save when the saved settings could not be read", async () => {
    mockGet.mockRejectedValue(new Error("boom"));
    const { result } = renderHook(useHook);

    await waitFor(() => expect(result.current.settingsRead.failed).toBe(true));
    await expect(act(() => result.current.saveAndValidate())).rejects.toThrow(SETTINGS_NOT_READ);
    expect(mockPut).not.toHaveBeenCalled();
    expect(mockPost).not.toHaveBeenCalled();
  });
});

const READING = { loading: true, failed: false, retry: jest.fn() };
const FAILED = { loading: false, failed: true, retry: jest.fn() };

function awsProps(settingsRead: typeof READING) {
  return {
    awsAccountId: "",
    setAwsAccountId: jest.fn(),
    awsRegion: "us-east-1",
    setAwsRegion: jest.fn(),
    awsAppRoleArn: "",
    setAwsAppRoleArn: jest.fn(),
    awsOrgSlug: "",
    setAwsOrgSlug: jest.fn(),
    awsCredentialSource: "instance_profile",
    awsPrefilled: false,
    awsSaving: false,
    awsConfigured: false,
    awsValidation: null,
    settingsRead,
    committedValues: {},
    saveAndValidate: jest.fn(),
  } as unknown as Parameters<typeof AwsCredentialsStep>[0]["aws"];
}

function gcpProps(settingsRead: typeof READING) {
  return {
    gcpProjectId: "",
    setGcpProjectId: jest.fn(),
    gcpRegion: "us-central1",
    setGcpRegion: jest.fn(),
    gcpZone: "us-central1-a",
    setGcpZone: jest.fn(),
    gcpOrgSlug: "",
    setGcpOrgSlug: jest.fn(),
    gcpCredentialSource: "vm_default",
    setGcpCredentialSource: jest.fn(),
    gcpServiceAccountKey: "",
    setGcpServiceAccountKey: jest.fn(),
    gcpServiceAccountEmail: "",
    setGcpServiceAccountEmail: jest.fn(),
    gcpBootstrapSaEmail: "",
    gcpPrefilled: false,
    gcpSaving: false,
    gcpConfigured: false,
    gcpValidation: null,
    settingsRead,
    committedValues: {},
    saveAndValidate: jest.fn(),
  } as unknown as Parameters<typeof GcpCredentialsStep>[0]["gcp"];
}

const steps = [
  ["aws", (read: typeof READING, onSave: () => void) => <AwsCredentialsStep aws={awsProps(read)} onSave={onSave} onSkip={jest.fn()} />],
  ["gcp", (read: typeof READING, onSave: () => void) => <GcpCredentialsStep gcp={gcpProps(read)} onSave={onSave} onSkip={jest.fn()} />],
] as const;

describe.each(steps)("%s credentials step", (_cloud, step) => {
  test("an unreadable saved configuration offers Retry, not a form, in any setup mode", () => {
    render(step(FAILED, jest.fn()));
    expect(screen.getByText(/settings couldn.t be loaded/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /save & validate/i })).not.toBeInTheDocument();
  });

  test("Save & Validate is unavailable until the saved settings are read", () => {
    const onSave = jest.fn();
    render(step(READING, onSave));
    expect(screen.getByRole("button", { name: /save & validate/i })).toBeDisabled();
  });
});

import { renderHook, waitFor } from "@testing-library/react";

const mockApiGet = jest.fn();
jest.mock("@/lib/api", () => ({
  api: {
    get: (...args: unknown[]) => mockApiGet(...args),
  },
}));

jest.mock("@/lib/auth", () => ({
  isAuthenticated: () => true,
}));

import {
  useStackOptions,
  invalidateStackOptionsCache,
  DEFAULT_STACK_OPTIONS,
} from "./useStackOptions";

beforeEach(() => {
  mockApiGet.mockReset();
  invalidateStackOptionsCache();
});

describe("useStackOptions", () => {
  it("fetches the install's stack options from the endpoint", async () => {
    mockApiGet.mockResolvedValue({
      cloud_provider: "gcp",
      options: DEFAULT_STACK_OPTIONS.options,
    });

    const { result } = renderHook(() => useStackOptions());
    await waitFor(() => expect(result.current.loading).toBe(false));

    expect(mockApiGet).toHaveBeenCalledWith("/api/v1/infrastructure/stack-options");
    expect(result.current.cloudProvider).toBe("gcp");
    expect(result.current.kubernetesOption?.label).toBe("Kubernetes + GCS");
    expect(result.current.kubernetesOption?.compute_label).toBe("Kubernetes (GKE)");
  });

  it("reflects an AWS install: EKS + S3 labels", async () => {
    mockApiGet.mockResolvedValue({
      cloud_provider: "aws",
      options: [
        {
          compute_stack: "kubernetes",
          storage_backend: "s3",
          label: "Kubernetes + S3",
          compute_label: "Kubernetes (EKS)",
          storage_label: "S3",
          available: true,
          recommended: true,
        },
        {
          compute_stack: "slurm",
          storage_backend: "nfs",
          label: "SLURM + NFS",
          compute_label: "SLURM",
          storage_label: "NFS",
          available: false,
          recommended: false,
        },
      ],
    });

    const { result } = renderHook(() => useStackOptions());
    await waitFor(() => expect(result.current.loading).toBe(false));

    expect(result.current.cloudProvider).toBe("aws");
    expect(result.current.kubernetesOption?.label).toBe("Kubernetes + S3");
    expect(result.current.kubernetesOption?.compute_label).toBe("Kubernetes (EKS)");
    expect(result.current.kubernetesOption?.storage_label).toBe("S3");
  });

  it("stays unknown, never the GCP defaults, when the fetch errors", async () => {
    mockApiGet.mockRejectedValue(new Error("network down"));

    const { result } = renderHook(() => useStackOptions());
    await waitFor(() => expect(result.current.loading).toBe(false));

    expect(result.current.cloudProvider).toBeNull();
    expect(result.current.kubernetesOption).toBeNull();
  });

  it("reports the provider as known only after the endpoint answered", async () => {
    mockApiGet.mockResolvedValue({ cloud_provider: "aws", options: [] });

    const { result } = renderHook(() => useStackOptions());
    expect(result.current.providerKnown).toBe(false);
    await waitFor(() => expect(result.current.loading).toBe(false));

    expect(result.current.providerKnown).toBe(true);
    expect(result.current.cloudProvider).toBe("aws");
  });

  it("does not treat the GCP fallback as a known provider when the fetch errors", async () => {
    mockApiGet.mockRejectedValue(new Error("network down"));

    const { result } = renderHook(() => useStackOptions());
    await waitFor(() => expect(result.current.loading).toBe(false));

    expect(result.current.providerKnown).toBe(false);
  });
});

describe("useStackOptions when the provider is not known", () => {
  it("reports an unknown provider with no options, never the GCP defaults, and can retry", async () => {
    mockApiGet.mockRejectedValueOnce(new Error("network down"));
    const { result } = renderHook(() => useStackOptions());
    await waitFor(() => expect(result.current.loading).toBe(false));

    expect(result.current.cloudProvider).toBeNull();
    expect(result.current.providerKnown).toBe(false);
    expect(result.current.providerFailed).toBe(true);
    expect(result.current.kubernetesOption).toBeNull();
    expect(result.current.options).toEqual([]);

    mockApiGet.mockResolvedValueOnce({ cloud_provider: "aws", options: [] });
    result.current.retry();
    await waitFor(() => expect(result.current.cloudProvider).toBe("aws"));
    expect(result.current.providerFailed).toBe(false);
  });

  it("does not keep a failed read: the next mount reads again", async () => {
    mockApiGet.mockRejectedValueOnce(new Error("network down"));
    const first = renderHook(() => useStackOptions());
    await waitFor(() => expect(first.result.current.loading).toBe(false));
    first.unmount();

    mockApiGet.mockResolvedValueOnce({ cloud_provider: "gcp", options: DEFAULT_STACK_OPTIONS.options });
    const second = renderHook(() => useStackOptions());
    await waitFor(() => expect(second.result.current.cloudProvider).toBe("gcp"));
    expect(mockApiGet).toHaveBeenCalledTimes(2);
  });

  it("is unknown while the read is in flight", () => {
    mockApiGet.mockReturnValue(new Promise(() => {}));
    const { result } = renderHook(() => useStackOptions());
    expect(result.current.cloudProvider).toBeNull();
    expect(result.current.kubernetesOption).toBeNull();
    expect(result.current.loading).toBe(true);
  });
});

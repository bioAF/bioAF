"use client";

import { useState, useEffect } from "react";
import { GcpSettingsContent } from "@/components/settings/GcpSettingsContent";
import { AwsSettingsContent } from "@/components/settings/AwsSettingsContent";
import { SmtpSettingsContent } from "@/components/settings/SmtpSettingsContent";
import { SlackSettingsContent } from "@/components/settings/SlackSettingsContent";
import { LlmSettingsContent } from "@/components/settings/LlmSettingsContent";
import { useStackOptions } from "@/hooks/useStackOptions";
import { Button } from "@/components/ui/Button";
import { Card } from "@/components/ui/Card";

type Tab = "cloud" | "gcp" | "aws" | "smtp" | "slack" | "seqera" | "llms";

// The cloud integration tab is provider-specific: a GCP install shows the GCP
// panel, an AWS install shows the AWS panel. The non-cloud tabs are identical on
// both. cloudProvider comes from the backend POLICY (useStackOptions); while it is
// unknown (loading or a failed read) the cloud tab is a neutral "Cloud" tab.
const NON_CLOUD_TABS: { key: Tab; label: string }[] = [
  { key: "smtp", label: "SMTP" },
  { key: "slack", label: "Slack" },
  { key: "seqera", label: "Seqera" },
  { key: "llms", label: "LLMs" },
];

export default function IntegrationsPage() {
  const { cloudProvider, providerFailed, retry } = useStackOptions();
  // Until the install's provider is known the cloud tab is neutral: neither provider's settings are
  // shown or read.
  const cloudTab: { key: Tab; label: string } =
    cloudProvider === "aws"
      ? { key: "aws", label: "AWS" }
      : cloudProvider === "gcp"
        ? { key: "gcp", label: "GCP" }
        : { key: "cloud", label: "Cloud" };
  const tabs = [cloudTab, ...NON_CLOUD_TABS];

  const [activeTab, setActiveTab] = useState<Tab>(cloudTab.key);

  // Keep the active tab valid when cloudProvider resolves after mount (the hook
  // starts on the GCP default, then may flip to "aws"): if we are still on the
  // cloud tab, follow it so an AWS install does not strand on a hidden "gcp" tab.
  useEffect(() => {
    setActiveTab((prev) => (prev === "cloud" || prev === "gcp" || prev === "aws" ? cloudTab.key : prev));
  }, [cloudTab.key]);

  // Honor ?tab= so deep links (and the Slack OAuth return) open the right tab.
  useEffect(() => {
    const tab = new URLSearchParams(window.location.search).get("tab");
    if (tab && tabs.some((t) => t.key === tab)) {
      setActiveTab(tab as Tab);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [cloudTab.key]);

  return (
    <main className="flex-1 overflow-y-auto p-6">
      <h1 className="text-2xl font-bold mb-1">Integrations</h1>
      <p data-testid="page-description" className="text-sm text-gray-500 mb-6">
        Connections to the outside services this instance uses: your cloud provider, SMTP, Slack, Seqera and LLM providers.
      </p>

      <div className="border-b border-gray-200 mb-6">
        <nav className="flex -mb-px space-x-8">
          {tabs.map((tab) => (
            <button
              key={tab.key}
              onClick={() => setActiveTab(tab.key)}
              className={`py-2 px-1 border-b-2 text-sm font-medium ${
                activeTab === tab.key
                  ? "border-bioaf-500 text-bioaf-600"
                  : "border-transparent text-gray-500 hover:text-gray-700 hover:border-gray-300"
              }`}
            >
              {tab.label}
            </button>
          ))}
        </nav>
      </div>

      {activeTab === "cloud" && (
        <Card className="max-w-2xl">
          <div data-testid="cloud-provider-unknown" className="space-y-3">
            {providerFailed ? (
              <>
                <p className="text-sm text-gray-700">
                  bioAF couldn&apos;t confirm which cloud this installation runs on, so its cloud
                  settings are not shown.
                </p>
                <Button onClick={retry}>Retry</Button>
              </>
            ) : (
              <p className="text-sm text-gray-500">Checking which cloud this installation runs on.</p>
            )}
          </div>
        </Card>
      )}
      {activeTab === "gcp" && <GcpSettingsContent />}
      {activeTab === "aws" && <AwsSettingsContent />}
      {activeTab === "smtp" && <SmtpSettingsContent />}
      {activeTab === "slack" && <SlackSettingsContent />}
      {activeTab === "seqera" && (
        <div className="bg-white rounded-lg shadow p-12 text-center max-w-2xl">
          <h2 className="text-lg font-semibold mb-2">Seqera Fusion</h2>
          <p className="text-gray-500">
            Support for Seqera Platform access tokens and Fusion file system licensing is coming soon.
          </p>
        </div>
      )}
      {activeTab === "llms" && <LlmSettingsContent />}
    </main>
  );
}

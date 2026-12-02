/** @type {import('next').NextConfig} */
const { version } = require("./package.json");

const nextConfig = {
  output: "standalone",
  // Next 16's `next dev` otherwise writes and keeps restoring a generated AGENTS.md in this directory.
  agentRules: false,
  // No page uses next/image, so the server-side optimizer (/_next/image, which fetches and decodes images with
  // sharp) is attack surface with no consumer. Disabled, the server answers it 404 before reading any parameter.
  // scripts/ci/frontend_image_smoke.sh checks that directly and through nginx.
  images: { unoptimized: true },
  // With the optimizer off nothing loads sharp, so its native libvips build stays out of the runtime image.
  outputFileTracingExcludes: { "*": ["node_modules/sharp/**", "node_modules/@img/**"] },
  env: {
    NEXT_PUBLIC_API_URL: process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000",
    NEXT_PUBLIC_APP_VERSION: version,
  },
  async redirects() {
    return [
      // Old home -> Dashboard
      { source: "/home", destination: "/dashboard", permanent: true },
      // Root -> Dashboard
      { source: "/", destination: "/dashboard", permanent: false },
      // Compute pipelines -> Pipelines
      { source: "/compute/pipelines/catalog", destination: "/pipelines/catalog", permanent: true },
      { source: "/compute/pipelines/runs", destination: "/pipelines/runs", permanent: true },
      // Compute notebooks -> Notebooks
      { source: "/compute/notebooks", destination: "/notebooks", permanent: true },
      // Old Compute pages were removed; send any stale bookmarks to the dashboard.
      { source: "/compute", destination: "/dashboard", permanent: true },
      { source: "/compute/cluster", destination: "/dashboard", permanent: true },
      { source: "/compute/jobs", destination: "/dashboard", permanent: true },
      { source: "/compute/quotas", destination: "/dashboard", permanent: true },
      // Environment -> Infrastructure
      { source: "/environment/components", destination: "/infrastructure/components", permanent: true },
      { source: "/components", destination: "/infrastructure/components", permanent: true },
      { source: "/components/:id", destination: "/infrastructure/components/:id", permanent: true },
      { source: "/environment/history", destination: "/environments", permanent: true },
      { source: "/environment/packages", destination: "/environments", permanent: true },
      // Admin -> Settings and Infrastructure
      { source: "/admin/cost-center", destination: "/infrastructure/cost-center", permanent: true },
      { source: "/admin/costs", destination: "/infrastructure/cost-center", permanent: true },
      { source: "/admin/backup", destination: "/infrastructure/backup", permanent: true },
      { source: "/admin/backups", destination: "/infrastructure/backup", permanent: true },
      { source: "/admin/users", destination: "/settings/users", permanent: true },
      { source: "/admin/access-logs", destination: "/settings/audit-log", permanent: true },
      { source: "/admin/settings", destination: "/settings/info", permanent: true },
      { source: "/admin/naming-profiles", destination: "/settings/naming-profiles", permanent: true },
      { source: "/admin/templates", destination: "/projects/experiment-templates", permanent: true },
      // Notebook settings merged into Workbench Settings (the Work Nodes page)
      { source: "/settings/notebooks", destination: "/settings/work-nodes", permanent: true },
      // Slack settings live in Settings > Integrations (Slack tab)
      { source: "/settings/slack", destination: "/settings/integrations", permanent: true },
      // Old experiment templates path
      { source: "/notebooks/templates", destination: "/projects/experiment-templates", permanent: true },
      // Experiment routes moved under /projects/
      { source: "/experiments/templates", destination: "/projects/experiment-templates", permanent: true },
      { source: "/experiments/:id", destination: "/projects/experiments/:id", permanent: true },
      { source: "/experiments", destination: "/projects/experiments", permanent: true },
      // Old pipeline paths
      { source: "/pipelines", destination: "/pipelines/catalog", permanent: true },
      // Auto-run config now lives per-experiment (experiment detail > Pipeline Runs tab)
      { source: "/pipelines/triggers", destination: "/pipelines/runs", permanent: true },
      // Old data paths
      { source: "/data", destination: "/data/browser", permanent: true },
      // Literature + Validation Studies moved from Data & Files into Lab Knowledge
      { source: "/data/literature", destination: "/lab-knowledge/literature", permanent: true },
      { source: "/data/literature/:path*", destination: "/lab-knowledge/literature/:path*", permanent: true },
      { source: "/validation-studies", destination: "/lab-knowledge/validation-studies", permanent: true },
      { source: "/validation-studies/:path*", destination: "/lab-knowledge/validation-studies/:path*", permanent: true },
      // Old references path
      { source: "/references", destination: "/data/references", permanent: true },
      { source: "/references/:id", destination: "/data/references/:id", permanent: true },
      // Old results path
      { source: "/results", destination: "/results/qc-dashboards", permanent: true },
      // Ingest -> Data upload
      { source: "/ingest", destination: "/data/upload", permanent: true },
    ];
  },
};

module.exports = nextConfig;

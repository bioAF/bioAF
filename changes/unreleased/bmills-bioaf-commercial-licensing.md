### Fixes

- Include Terraform's license in the backend and backend-init images. The
  bundled `terraform` binary is under the Business Source License 1.1, which
  must accompany every copy; its text now ships at
  `/usr/local/share/doc/terraform/LICENSE.txt`.
- Include third-party notices in the frontend image. The production build
  compiles its dependencies into its own files and drops their license texts,
  so the image now carries `/app/THIRD_PARTY_NOTICES.txt`, generated at build
  time. It lists each third-party package the web frontend is built from with
  its version and declared license, plus every license and notice file the
  package carries, including those for components it vendors (such as the
  packages Next.js bundles under `dist/compiled`).

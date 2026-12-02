### Security

- Require FastAPI 0.163.2 or later. Earlier releases spent quadratic CPU collecting unused query, header and form
  fields (GHSA-f56c-v883-vx8r). The installed version was already 0.165.0; the declared minimum now matches it.
- The backend and frontend service images now apply Debian and Alpine security updates published after their base
  images (including libzstd, shadow, OpenSSL and BusyBox fixes). Release builds and every `./bioaf` build
  (including setup's build from source when no release image can be pulled) refresh these updates instead of
  reusing a cached layer.
- The backend images no longer ship the base image's global pip, and the frontend image no longer ships npm, npx,
  corepack or yarn. The services never run them. `docker compose exec backend pip ...` and
  `docker compose exec frontend npm ...` stop working; Work Nodes and notebook images keep their package managers.
- The backend image no longer installs cairo or gdk-pixbuf, which PDF reports never used. This also removes libtiff,
  libX11, libxml2 and related libraries from the image. Provenance PDFs render as before.

### Maintenance

- Floor the development tools' `cross-spawn` at 7.1.0 (GHSA-ghv9-86vm-4v8m).

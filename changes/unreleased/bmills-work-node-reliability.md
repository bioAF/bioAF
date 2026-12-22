### Upgrading

- **Work Node versions built before this release are launched only after their image is verified.**
  A stored image name must resolve to exactly one image in this installation's project or account;
  otherwise the launch is refused and rebuilding the version fixes it. Nothing is rebuilt or rewritten
  automatically.

### Work Nodes

- Give every Work Node image build its own image and its own build archive. A retry or rebuild never
  replaces, deregisters or deletes an earlier image, so earlier ready builds and running nodes keep
  theirs. Earlier images keep accruing storage charges until an operator retires them
  ([Work Node images](docs/operations/work-node-images.md)).
- Mark a Work Node version ready only when its build produced exactly one private image owned by this
  installation, and launch that exact image. A launch never picks the newest image that shares a name,
  and never boots an image ID it cannot verify as this installation's build.
- Keep a Work Node's reported SSH policy and launch record when they arrive while the node is still
  launching.

### Security

- Every release now runs the full post-quantum transport fixture matrix against the backend image it just published
  and records the result in a **Transport fixture verification** block in its release notes (pending, passed or
  unverified, with the published digests); an unverified release opens one tracking issue that closes when the same
  release later passes. A release is marked passed only when its verification job succeeded in that run and attempt
  for the exact published backend digest. This is fixture verification of the published images, not live acceptance.
- Pull requests run the Docker transport fixtures in two shards only when they change a transport input, including
  API, service or SDK code that opens its own network connection (or carry `ci:full`), and the backend image build now checks that the image keeps hybrid SSH key exchange.
- New operator documentation: [Transport acceptance](docs/operations/crypto-acceptance.md) states exactly what bioAF's
  post-quantum transport protects and how to run the targeted S1-S7 acceptance cases; the
  [cryptography inventory](docs/operations/crypto-inventory.md) now records every path's coverage state, owner and
  next action; [follow-on work](docs/operations/crypto-followups.md) orders the remaining transport, key-wrapping and
  signature items.

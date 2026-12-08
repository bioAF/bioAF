### Fixes

- **Host maintenance reads each entry of a deb822 `.sources` file on its own.** An organization's enabled
  Docker entry is now respected even when the same file also has a disabled entry, so maintenance no longer
  re-adds Docker's public repository beside it. Disabled entries and comments naming Docker still do not count.

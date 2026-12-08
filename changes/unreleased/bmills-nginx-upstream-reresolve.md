### Fixes

- **An update no longer leaves the site showing a gateway error.** nginx looked up the application containers
  only when it started, and an update replaces those containers without restarting nginx. When a replaced
  container came back on a different internal address, every page returned 502 until nginx was restarted by
  hand. nginx now follows the containers by name, and an update that changes nginx's configuration restarts
  nginx on it. Updating to this release restarts nginx once.

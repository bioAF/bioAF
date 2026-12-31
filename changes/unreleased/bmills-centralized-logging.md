### Upgrading

- AWS: before updating, run the new release's `./install-aws.sh --reconcile-permissions --region REGION`. It creates
  this installation's CloudWatch Logs groups (`/bioaf/<account>-<region>/application` and `/workload`, 30-day
  retention on creation) and the new collector policy. Then update bioAF, then run **Check for Infrastructure
  Updates**, which adds the workload log collector's role and installs it in the cluster. See
  `docs/operations/aws-permissions-reconcile.md`.
- On a GCE or EC2 host that collects its logs (the default `BIOAF_LOG_DELIVERY=stdout`), the first update from
  v2026.12.36 or earlier stops once with "The update helper is ready ... Retry the update to continue."; retry it.

### Logging

- Centralized logs on AWS: the EC2 host ships this installation's container output to CloudWatch Logs with AWS for
  Fluent Bit, and `BIOAF_LOG_DELIVERY=direct` ships the backend's records to CloudWatch Logs, as on GCP with Cloud
  Logging.
- System Logs for a Pipeline Run on EKS now come from the retained workload logs after the pod is gone, as on GKE.
  Only the head container of a pod the run's own Job controls is collected and read.
- Both managed host collectors now export only this installation's own services, with the backend's sanitized
  records and recognized startup, shutdown and request (method and status) events. Other bodies, including nginx
  request targets, Uvicorn tracebacks and database errors, stay in the local container logs (`./bioaf logs`).
- The direct sink no longer waits on the network while logging and reports dropped records on stderr with a
  count and reason. A failed credential load no longer falls back to the VM's default identity.

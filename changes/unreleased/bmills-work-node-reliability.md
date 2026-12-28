### Upgrading

- **Work Node versions built before this release are launched only after their image is verified.**
  A stored image name must resolve to exactly one image in this installation's project or account;
  otherwise the launch is refused and rebuilding the version fixes it. Nothing is rebuilt or rewritten
  automatically.

- **AWS installations: run the installer's IAM reconciliation.** It stops the application and the roles it
  creates from changing or removing a Work Node's identity tags after launch, or deleting all tags at once.

### Work Nodes

- Give every Work Node image build its own image and its own build archive. A retry or rebuild never
  replaces, deregisters or deletes an earlier image, so earlier ready builds and running nodes keep
  theirs. Earlier images keep accruing storage charges until an operator retires them
  ([Work Node images](docs/operations/work-node-images.md)).
- Mark a Work Node version ready only when its build produced exactly one private image owned by this
  installation, and launch that exact image. A launch never picks the newest image that shares a name,
  and never boots an image ID it cannot verify as this installation's build.
- Offer and launch exactly the machine a Work Node choice advertises. On AWS the 16-CPU V100 choice
  would launch an 8-vCPU `p3.2xlarge`, so it is shown as unavailable and refused instead of shrunk;
  choices that are the same EC2 machine are listed once (older clients can still send either name).
  Each new node records the native machine it was requested as (`allocation` in the API).
- Publish every deployed AWS public subnet as a Work Node placement candidate (`work_node_subnets`,
  a new compute output that changes no resources). Until the compute deployment is refreshed, the one
  existing subnet stays the only candidate.
- Start AWS Work Nodes with many input files: the startup script is sent compressed, and a launch that still
  cannot fit is refused with a clear message before anything is created.
- Publish each AWS Work Node's host key fingerprint in a tag fixed at launch, and require instance metadata
  session tokens. An operator can verify a node's SSH host with bioAF down
  ([runbook](docs/operations/work-node-host-verification.md)).
- Try the next zone only when the cloud confirms the previous one has no capacity; on AWS this now uses
  every deployed zone. An unanswered request is never retried elsewhere: it is reconciled, and a VM that
  appears later is recorded for the operator instead of being started.
- Show a newly launched Work Node as awaiting its first report until the node actually reports, instead of
  as reporting from the moment it was created.
- Save a Work Node's `/outputs` file by file before deleting it: every regular file must be stored with the
  same size and contents (large files in checked parts), links are never followed, and the VM is deleted
  only after the provider confirms it is gone. A long save continues from its checked progress on the next
  attempt; a copy that outlives its connection is recovered without trusting its destination.
- Register a stopped node's outputs from what was proven saved, and keep registration and relocation owed
  (retried in the background) if they fail, instead of finishing the Stop without them.
- Keep a Work Node's reported SSH policy and launch record when they arrive while the node is still
  launching.
- Check a Work Node's outputs once more just before deleting it, and keep the VM when anything was written,
  changed or removed since the save was proven.
- Publish recovered outputs only where their own earlier copy (same ownership and bytes) or nothing is, under
  storage write admission, and never register a later object in place of a saved one. Remove only the
  recovery copies bioAF recorded; anything else under the recovery prefix is kept and listed for the operator.
- Keep the notebook pages and their Stop, sync, access and output registration away from Work Nodes.
- Treat an EC2 "not found" as gone only after bioAF's own termination of that VM was accepted.
- Make a Work Node available only before its readiness deadline, and only once the provider reports its
  machine type and image (GCE reads the image from the boot disk). A GCE image shared publicly through its
  IAM policy is refused, as on AWS.
- Save to the working bucket and storage generation the launch recorded, not to a default changed since.
- Record a Work Node image build before sending it: a build whose reply was lost is settled from the image
  only that attempt can produce, and a build the provider refused fails at once so it can be retried.
- List and record each Work Node machine at the size its provider launches (the AWS T4 choice is
  `g4dn.2xlarge`, 32 GiB, not GCE's 30 GB).
- Require the backend's launcher identity and the creation time to match when verifying a Work Node's SSH
  host with the database down, and read every page of the CloudTrail history.
- Prove each earlier recovered publication again before removing the recovery copy behind it, and publish
  it again if it was removed.
- Register late Work Node objects only when the node's shutdown capture tagged them, so an interrupted copy's
  leftovers are never registered as outputs.
- Leave a released Work Node's outputs untouched when its storage was replaced since launch.
- Stop a Work Node whose launch result was never recorded only from what the provider settled its recorded
  requests to, never from a listing.
- Fail a starting Work Node whose launch was interrupted with nothing outstanding, so it stops counting
  against the user's limit; verify the pinned image on resumed and discovered launches too.
- Claim each discovery round under the row lock, and never replace a recorded VM identity.
- Act on a Work Node VM (save, contact, delete) only when its immutable ID, managed, session, launch and
  owner labels, deployment and pinned image all match what its launch recorded, on both clouds.
- Confirm an EC2 Work Node gone only from its `terminated` state, not from a "not found" right after
  termination.
- Apply the full Stop claim check (fresh, inside its attempt's time, same attempt and VM) to every Stop
  write and to the final record; count an interrupted attempt that ran out of time as a failed attempt; and
  answer 409 when a Stop is taken over mid-attempt.
- Apply a Work Node image build's result, its submission reply or its refusal only while the database still
  records that build attempt, so a replaced attempt never becomes ready.
- Resume a Work Node save whose transfer finished but whose verification ran out of time on the copies
  already made, so each retry carries the earlier checks forward instead of copying everything again.
- Relay a Work Node file with at most 8 MiB in memory at any object size (larger S3 parts are spooled to a
  temporary file), settle a relay whose completion reply was lost from the finished object, end an earlier
  relay's writer before starting another, and end every relay writer a Stop left open during File work.
- Allow an SSH key replacement only once each recorded Work Node instance is proved terminated or absent by
  the provider itself, not from an empty listing; the update gate now treats a listed VM that carries a
  durable node's session tag but another identity as unsafe.
- Launch an EC2 Work Node only from a complete deployment (Region, account, instance profile, and subnets
  in that Region); settle a GCE launch only from its own attempt's VM and its own insert operation (kept
  even when the answer was uncertain), never another attempt's under the same name.
- Refuse Work Node host verification from a recorded binding that lacks its immutable ID or launch, or whose
  recorded name names another instance.
- Run background Work Node Stops as bounded owned background work (at most 4 at a time), so a long save no
  longer delays report rounds, launches or other Stops; cap every SSH wait by the attempt's remaining time
  and never start a copy that cannot finish within it.
- Show each Work Node machine's memory in the unit its provider states (GiB on AWS, GB on GCP as before).
- Before sending a Work Node launch, refuse an image whose architecture or boot mode the machine cannot run,
  and on GCP skip zones that do not offer the machine type or its GPU; a GCE VM with the right GPU count
  but another GPU model is a mismatch.
- Refuse a new EC2 Work Node launch after a confirmed compute teardown, whose networking settings are kept.
- Register and move a Work Node output only as the exact version its save verified; a later replacement
  leaves the work owed and the File waiting.
- Release a Work Node only on proof that its exact VM is gone (an EC2 "not found" never is, however late),
  record that proof, and reconcile an accepted deletion before saving or deleting again; key replacement
  uses the same proof.
- Read, save and terminate an EC2 Work Node in the Region, account and installation its launch recorded.
- Settle a Work Node launch only once every recorded request is settled: one VM with another request still
  unanswered, a VM that is not the recorded answer, two VMs, or an undated GCE failure is unresolved.
- Never fail an EC2 Work Node launch over to another zone on a refusal the SDK received after retrying the
  same request: an earlier send may have been accepted.
- Resume readiness of a bound Work Node launch that a restart left without an observer, with one observer per
  launch; complete a GCE binding recorded without its immutable ID from the launch's own settlement before
  anything is observed, saved or deleted.
- Count an expired Stop attempt exactly once, together with marking it settled, and recheck the background
  retry bound when the Stop runs, so background work never starts a fourth attempt.
- Prove files in ranges from the next attempt on when their whole-file digests did not finish, and halve a
  range that did not finish, so a slow node's large files still make progress across attempts.
- Settle every interrupted copy (keeping a recorded timeout) before a save sends anything new, never resume a
  retired relay, and prove a timed-out single-file copy that did deliver instead of relaying it again.
- Admit a Work Node save as a background storage write (a storage pause refuses it before anything is sent),
  publish relayed files create-only on both clouds, and end unfinished multipart uploads that interrupted
  copies left under the session's prefixes.
- Bound every Stop wait (provider reads, the deletion request, storage reads) by the attempt's remaining time,
  prove the Stop claim again after waiting for a relay slot, and bound each File work pass to 10 minutes.
- Keep registering untagged shutdown captures of Work Nodes launched before this release (unless an
  interrupted copy wrote to their usual prefix), and register captures that arrive up to 15 minutes after
  the release.
- Never make a Work Node image build ready, or boot its image, outside the provider, project or account and
  Region its submission reserved.
- Verify a Work Node's host only when its recorded name, zone and project or account agree with the
  deployment asked about and with the provider's record.
- List and launch Work Node machines through one availability decision (catalog, then the deployment's own
  offerings, read at most every 5 minutes per target); refuse a launch whose image compatibility cannot be
  read, and on GCP check every candidate zone and the boot features newer machine families need.
- Include the node's boot in each saved file's identity, and open every path component beneath `/outputs`
  without following links, so a reboot or a directory swapped for a link is never taken for the saved file.
- Run one File work pass at a time per Work Node: every write is guarded by the pass's own claim.
- Commit a Work Node's output registration before moving it, keep completed moves when a later one fails, and
  let a timed-out File work pass write only under its own claim.
- Write Stop progress in pages (only the checks that changed, and the operation log on its own), so saved
  progress is never lost to a later write; a slow storage-side range read also halves the range.
- Bound revalidation reads and every relay storage call by the attempt's remaining time (a revalidation that
  ends late never authorizes deletion), and keep File work inline after a Stop to 60 seconds.
- Judge a Work Node image's compatibility only in the zones that offer the machine (a zone without it no longer
  blocks the launch), and on EC2 only from complete architecture and boot-mode evidence.
- Make a Work Node image build that was in flight across the upgrade ready only with its verified image.
- Copy a single Work Node file by streaming it from a node program that opens it beneath `/outputs` and
  checks its identity before and after, never by a path the storage CLI resolves itself.
- Keep a Work Node launch's account and Region separate everywhere, read and act only in the recorded
  deployment, and refuse a node whose record and launch journal disagree.
- Refuse a launch once its pinned GCE image is replaced; correlate GCE settlement with each insert's target
  VM ID; complete failed, partially bound launches through bounded discovery.
- Require reservation ownership and installation evidence in EC2 host verification, and keep image builders out
  of Work Node inventory.
- Refuse downloading a File whose stored object is no longer the version it was registered as.
- Reconcile an unanswered deletion before saving or deleting again, reserve time for every Stop's final
  record, and record release proof for simulated Stops so key replacement works after them.
- Read the provider for key replacement without holding the credential lock, publish output copies without
  holding the File lock, and upload image build archives after the version lock is released.
- Never end uploads under the shared usual prefix, isolate a retired copy's objects before trusting them, and
  write Stop progress as independent bounded pages.
- Snapshot key replacement state before the provider check; accept a GCE binding's zone only from a request
  actually sent there; correlate a GCE VM only through a successful insert naming it; keep a missing VM ID
  missing until correlated evidence supplies it.
- Renew the Stop claim after every finished copy and reuse finished copies after a takeover; trust a timed-out
  copy only as a protected copy of an immutable version; sign File downloads for the registered version.
- Prove File work ownership before every file's effect; re-prove an image build immediately before dispatch;
  judge each deletion by its own record.
- Tag image builders by role so Work Node inventory excludes only them; bound the copy wrapper's wait and
  report timeouts explicitly; store range proofs as appended pages with the attempt that produced them.
- Bind each range proof to the file version and stored copy it proves, and never let a full Stop write drop
  or restore proof pages.
- Never read or release a VM whose immutable ID no request of its launch recorded, or that another Work Node
  backend (including local mode) bound; refuse EC2 deployments whose candidates cannot each identify one
  request.
- Make one delivery decision for the attempt that copied a file and every successor, and set aside the
  origin of any delivery a final check disproves.
- Settle a GCE request only from finished inserts naming exactly one VM, and conclude "no VM" only from its
  own recorded operation.
- Prove File work ownership again after each remote copy, at each relocation's commit and before every
  cleanup deletion.
- Settle an outstanding Work Node deletion only from its own recorded provider operation (GCE), never on
  elapsed time or an unrelated failure; an EC2 deletion whose reply was lost stays `delete_unconfirmed` for
  the operator. The app policy gains no CloudTrail access.
- Refuse downloads of a registered version the store cannot pin, and serve File content only as its
  registered version.
- Track each launch discovery round's in-flight read, bound every settlement read, apply readiness results
  only to the binding they observed, and advance launches off the heartbeat.
- Bound relay abandonment and settle a Stop's launch within the attempt's remaining time; commit a legacy
  build's record before inspecting its image; decide machine availability in one place for the listing and
  every launch.
- Judge every Work Node VM identity by the complete recorded target (exact placement, deployment snapshot,
  project, immutable ID), for observations, settlement, readiness writes and GCE absence.
- Record and read release proof through one validated check for live Stop, interrupted and expired Stop
  recovery and key replacement; a proven release finishes the Stop before any retry counting.
- Validate persisted save proof (range bounds, digests, coverage) and rebuild it by one rule across attempts.
- Keep Work Node claims alive through slow relay waits and final revalidation; prove File work ownership
  before each relay cancellation; release each build's row before polling the next build.
- Settle partial and unbound launches as the launch's one in-flight read within the Stop's remaining time.
- Serve a File only as its recorded version; a File whose evidence a move left unproven is kept but shown or
  downloaded only when its bytes are proven again. S3 Files recorded by ETag download as the matching
  immutable version.
- Recognize simulated Work Nodes recorded before simulated launches were marked.
- Accept a Work Node VM's complete security-group set (including the private backend sync group) and a
  legacy single-subnet placement; list GCE VMs by ID through the SDK's request type.
- Guard readiness and every Stop write by the complete recorded binding; coordinate settlement reads apart
  from the launch journal for as long as each read's budget; treat EC2 terminations refused after SDK retries
  as possibly accepted.
- Commit each environment build's completion event with its ready state.
- Let positive verification restore access to a File a move left unproven; compare recorded and current
  versions in the storage BAL so unchanged S3 Files recorded by ETag download.
- Decide every Work Node launch request against the locked journal, so one launch never sends a second
  request while another may have made a VM.
- Guard every binding write, Stop, recovery and report completion with one complete binding fingerprint
  (VM, project, launch attempt, owner, route, recorded target and requests).
- Read launch evidence only through the versioned reader; a malformed journal is never acted on and never
  stops other launches from advancing.
- Settle GCE launches in their recorded project from this VM's own insert or delete operation only.
- Run each readiness window from the successful create (else the live request's send); discovery and takeover
  never restart it, and one guarded claim commits it.
- Stage Work Node inputs only as their recorded version, refusing a File whose stored copy changed.
- Keep the provider digest recorded at registration, so a copy a move could not prove is shown again when
  its digest matches; download unchanged S3 objects written before versioning as their pinned null version.
- Require the recorded deployment at every launch send and bind; a later answer never contradicts a
  created one.
- Fingerprint the raw recorded launch evidence (version and discovery included) and validate nested target
  evidence; a Stop whose binding changes ends recoverable with its key kept.
- Stage inputs as their exact recorded version with the Work Node role's new read of object versions, a
  single shared fetch helper and scientist-owned files; read input storage before the credential lock.
- Recover a launch's recorded project from either journal version; require the complete target on GCE
  delete evidence; claim report rounds only for the binding selected; keep a saved output's digest.
- A Stop acts only on the binding it claimed; launch sends and binds share one complete launch contract
  (attempt, owner, route, the whole recorded target); contradictory project or request evidence and
  malformed request fields are never acted on.
- Work Node input eligibility is one shared decision (deleted Files refused); storage read errors are
  normalized at the BAL; S3 inputs stage only as a pinned immutable version.
- Only Work Node roles may read object versions; staged inputs stay root-owned and readable.
- A Stop releases only the exact binding its own settlement recorded, and ends recoverable (never left
  stopping) when its binding changes while it still holds the claim; a launch's contract is captured at
  its reservation and a reply binds only while the request it answers is unchanged.
- Launch journals with a present field of the wrong type are unreadable; GCP bindings require one recorded
  project; object-version reads are granted by the Work Node role's tag; S3 pins require a versioning-enabled
  bucket and report normalized storage errors.
- A Stop works only from the claim and binding its own claim write won; a launch records its complete
  contract with its reservation, and no phase binds, publishes, observes or acts on a row that no longer
  matches it.
- A missing launch request list is missing evidence; login-key replacement compares the complete binding
  evidence; legacy single-subnet launches bind at once; EC2 VMs are read only in their recorded Region; the
  object-version grant names the Work Node role exactly; legacy Files are served only from storage that keeps
  versions.
- The launch contract covers the sending process, reservation time and requested machine allocation, and every
  guarded write compares the complete launch evidence; incomplete modern journals are never read as legacy and
  fail at their window; a bound VM needs one settled created request; Stop and key replacement share one
  reading of a row's VM evidence; a Stop claims only the binding it selected, decides takeover from the row it
  replaced and records every outcome only under its claim; S3 versioning is decided once per File read, for
  content too.
- A damaged modern record (missing journal, attempt or valid times) is never read as legacy and expires at its
  window; settlement correlates a VM with its own request; negative settlements and expired-attempt counts are
  guarded like bindings and live claims.
- Every launch-driven failure is guarded by the evidence it read; a replaced container's in-flight work no
  longer blocks recovery past the launch's window; one request-correlation decision covers bind, recovery and
  authorization.
- Requests are counted as they are opened and contradictory refusals are unreadable; discovery claims and every
  status change are guarded by the evidence read; stale observers are taken over inside the launch window; the
  recorded answer must match exactly; adapters supply correlation and account evidence (no provider branches in
  shared Work Node policy, enforced by a BAL guardrail).
- The provider's own answer is verified the same way at the first reply and in recovery; refusals need a reason
  and answer time; readiness results come only from the recorded observer; discovery never writes to a node a
  Stop owns; image build and machine catalog mechanics live behind the BAL, and every decision owner is checked
  for provider branches.
- Reported immutable IDs are kept as evidence; earlier-release journals keep their reading across rewrites; the
  readiness observer's identity is passed explicitly and stamped when claimed; route and image platform mechanics
  live behind the BAL, and no decision owner names a provider in any form (only the cluster catalogs' own cloud
  tags are exempt).
- A GCE insert's reported VM is kept when its wait times out; an absence never settles a request whose reply named
  a VM; a found VM is correlated through its insert however much of the reply was recorded; every readiness
  writer uses one guarded claim and the binding committed after it.
- GCE refusals are classified by structured operation error codes only; a self-contradicting insert reply is
  marked and never settled automatically; the VM an insert names is kept from before polling; operation polling
  runs off the event loop; readiness claims and renewals stop once the node leaves `starting` or a Stop owns it.
- GCE insert evidence is recorded as each poll names it; a failed insert naming a VM never fails over; a
  completion carrying only structured errors is a failure; a reported VM settles to none only from GCE's own
  delete operation of exactly that VM; a discovery round that loses the readiness claim writes nothing.
- Every immutable ID a launch's evidence names is kept and must be resolved on its own; one GCE operation
  classifier serves launch, recovery and deletion; a VM made and then deleted outside bioAF is a removal (bound,
  recorded with its save gap, never "nothing was created"); the BAL declares the typed send, report and settle
  contract and both adapters implement it.
- GCE settlement collects every fact (VM, own or dated inserts, deletes) before deciding; a removal is a durable
  journal record that never binds a VM; read-only key checks never write launch evidence.
- Launch evidence invariants enforced structurally: every observed ID is persisted before verification on both
  clouds; a removal is validated against its launch and terminal for binding, access and deletion; GCE operations
  are accepted by one rule; deletions are found by immutable ID; exhaustive invariant tests cover the decision
  space and bounded event sequences on both clouds.
- One owner for launch evidence decisions (`work_node_evidence.launch_verdict`): providers report normalized
  facts only and persist each observed identity as it is read; bound-VM readiness, contact and deletion check the
  provider's deletion facts; a removal grows only to a proven superset; a release proof must cover every identity.
- Launch evidence is decided from the database alone: a settlement read records an open marker first, every bound
  VM observation persists the identities and deletion evidence it sees, and the recorded answer stays immutable while
  evidence accumulates.
- Every launch read (settlement with its verification, readiness, contact, Stop's checks and deletion confirmation)
  runs under one durable read: its marker is recorded first, every observation is kept even after a failed write,
  and an unsaved observation keeps the launch unresolved; no verdict, removal or release proof holds while a read is
  open. Stop and login-key replacement share one release rule covering every identity, and a Stop's "nothing made"
  stands only while the evidence it read is unchanged.
- The durable read now spans the first provider reply to the committed decision: a launch's own reply and its
  intermediate operation evidence are kept through failed or cancelled writes; a read counts only once its record is
  cleared against exactly the evidence it wrote; EC2 deletion evidence is kept page by page; GCE identities met inside
  a readiness check or a pre-delete check are kept before anything else; an interrupted read is reconciled by a full
  re-read once the process that made it has ended.
- Evidence completeness is one prerequisite for every decision: a read that continues an interrupted one clears its
  record only after it finishes reading; observations that cannot be saved as evidence travel in the read's record;
  ownership of a read is never handed over by elapsed time, only by the owner's restart or by a replacement backend's
  startup registration; rejected evidence writes fall back like failed ones; a launch with nothing outstanding gets
  the same read and verdict as any other; readiness continues on a recovered binding. The deleted-before-available
  message no longer claims outputs were lost.
- One recovery operation for every launch read: one ownership rule (never elapsed time, never another container's
  process ID; a replacement backend's registration counts only once saved), one evidence write with its fallbacks, and
  one result that every caller uses as is. The separate time-limited settlement lease is gone. Continuing an
  interrupted read now also checks the provider's VM list; GCE keeps every VM ID its failed-create check meets and its
  deletion facts page by page; malformed carried evidence keeps a node unresolved.
- Continuing an interrupted launch read now lists the project or Region the launch recorded (never the configured
  one) as part of the same provider read, keeps each listed VM as its page arrives (one no launch request names is kept
  attributed to none and keeps the node unresolved), and treats a failed page, a listed VM without an ID or a list
  missing a VM that exists as incomplete. One time limit covers the whole continuation. A launch interrupted while
  waiting for the cloud's reply, with no answer recorded, is no longer continued automatically. Every runner record
  carries the backend registration, so a replacement backend can take over an unfinished launch. A Stop's deletion now
  uses the read's own result.
- Continuing an interrupted launch read is now one provider read (the launch's requests and the VM list together) and
  one decision on everything it found, for a launch already bound to its VM as for one that is not: a VM the list
  shows existing is never treated as deleted, a VM the EC2 list shows terminating is recorded as being deleted, and
  new evidence of an unknown outcome or a pending deletion stops binding, deletion and release. A launch interrupted while waiting for the cloud's reply is
  continued again once that request has the VM's ID or the cloud's operation reference recorded, including an ID kept
  only in the read's own record when every database write failed (only one with neither stays unresolved). A VM kept attributed to no request now records its zone and name, and the next Stop confirms its
  deletion by reading exactly that VM, so a node whose stray VM an operator deleted can be released; the zone and name
  survive a database write outage, and such a VM recorded earlier without them stays unresolved instead of making the
  launch record unreadable. The GCP VM list no
  longer fetches its first page on the event loop, and a malformed carried request key keeps a node unresolved instead
  of raising.
- A recovered launch keeps its recovery record until every source agrees, so a Retry Stop never releases a VM the cloud's
  list still shows; a listed VM without a recorded zone makes the next Stop list the VMs again; a bound recovery dates
  an earlier release's GCP requests by the node's creation; and recovery always reads what a takeover persisted.
- A Stop requested while an ordinary check of the same VM finishes no longer answers 409 or ends with an unknown state,
  and a Stop that continues an interrupted deletion confirmation records `stopped` once it proves the VM gone; a
  replaced VM or a competing Stop still stops it.
- A Stop next to a VM check that just finished proceeds normally, for a bound VM or a launch still discovering its VM;
  a check still running, a replaced record or another VM still stops it. A deletion confirmation that could not list
  the VMs once continues from that check, so it still proves the VM gone. Reports and heartbeats share one guarded
  write: a late report or heartbeat never overwrites newer policy, never writes to a moved or stopped node, and an
  older report round never overwrites a newer one.

# Director Service Lifecycle

P1.6.3 adds app-level lifecycle control for the Workbench (8766) and DirectorBridge (18790). It does not register Windows services and it cannot control legacy processes that have not loaded this code.

## States and gates

`HEALTHY` means the HTTP listener can answer. `READY` means new work is accepted. `DRAINING` rejects new mutating Workbench requests and new Bridge production MCP calls while existing requests/queued generation operations finish. `SAFE_TO_STOP` requires no other active HTTP request, no active generation operation, no Comfy job known to be running/queued, and explicit acknowledgement of every still-unknown job. `STOPPED` is recorded after the normal server loop closes.

Startup never replays a job manifest. A stable `client_operation_id` is atomically reserved before Workbench starts ComfyUI or posts a graph. If that ID already exists in any state, the new request is rejected without another submit. `preparing`, `submission_unknown`, and missing-history records remain unresolved until an operator reconciles them; lifecycle acknowledgements are audited separately and do not rewrite the job ledger.

## Authentication and endpoints

Lifecycle writes require a 43-character-or-longer secret (32 random bytes, base64url) in `X-Director-Maintenance-Token`, a loopback peer, and the service's loopback listener. Tokens are not logged. Read-only status endpoints are loopback-only. If a token is absent, lifecycle writes are disabled.

Provision once from a policy-approved PowerShell session:

```powershell
E:\LocalAI\Agents\Initialize-DirectorMaintenance.ps1
```

The script creates per-user token files under `%LOCALAPPDATA%\DirectorAgent\secrets` and removes inherited file ACLs, granting access only to the current Windows SID. It refuses implicit token rotation. Start scripts load the tokens without printing their contents.

Workbench endpoints:

- `GET /health`
- `GET /admin/identity` — frozen startup build, PID/time, source revision, protocol/capabilities, Scene assertion version, workflow/catalog hashes, and whether source files still match startup.
- `GET /admin/lifecycle`
- `GET /admin/preflight?base=http://127.0.0.1:8188` — read-only Comfy queue/history reconciliation. Missing evidence remains UNKNOWN.
- `POST /admin/maintenance`
- `POST /admin/safe-to-stop`
- `POST /admin/shutdown` — accepted only from SAFE_TO_STOP.
- `POST /api/scene/preflight` — no-submit graph construction and assertion; no ComfyUI, asset, job, task, or model side effects.

Bridge has corresponding `/health`, `/admin/identity`, `/admin/lifecycle`, `/admin/preflight`, and authenticated maintenance/safe-to-stop/shutdown endpoints. Bridge preflight includes Workbench identity and job reconciliation. `GET /health` alone is not version proof.

## Scene route dry-run

The Bridge MCP tool `preflight_scene_route` takes a raw Scene intent. Workbench applies the Director's `image_standard.apply_standard` compiler, resolves the published Scene workflow, performs the same graph pruning/binding and `assert_scene_graph` used by real submission, and returns asset type, workflow/catalog/graph hashes, prompt SHA, nodes, reference policy, verdict, and side-effect flags. The production and dry-run paths share `prepare_scene_execution_graph`; dry-run has no Comfy client call or model loader.

## Operator sequence for updated services

Use a policy-approved PowerShell session. Do not force-end a PID.

```powershell
E:\LocalAI\Agents\service-maintenance.ps1 -Service Bridge -Action Status
E:\LocalAI\Agents\service-maintenance.ps1 -Service Workbench -Action Status

E:\LocalAI\Agents\service-maintenance.ps1 -Service Bridge -Action Drain -Reason "planned update"
E:\LocalAI\Agents\service-maintenance.ps1 -Service Workbench -Action Drain -Reason "planned update"

# Review preflight output. Explicitly list every UNKNOWN job to preserve.
E:\LocalAI\Agents\service-maintenance.ps1 -Service Bridge -Action SafeToStop -Reason "jobs reconciled; unknowns preserved" -AcknowledgeUnknownJobId <id>
E:\LocalAI\Agents\service-maintenance.ps1 -Service Workbench -Action SafeToStop -Reason "jobs reconciled; unknowns preserved" -AcknowledgeUnknownJobId <id>

E:\LocalAI\Agents\service-maintenance.ps1 -Service Bridge -Action Shutdown -Reason "planned update"
E:\LocalAI\Agents\service-maintenance.ps1 -Service Workbench -Action Shutdown -Reason "planned update"
```

Bridge drains first so no new MCP production call can reach Workbench. Both preflights remain available during drain. Start Workbench first using `start-workbench.bat` in its visible console, then start Bridge using the project's `Start-DirectorBridge.ps1`. The Workbench PowerShell launcher now runs Python in the foreground instead of hiding it. Do not use an execution-policy bypass; if local policy blocks the script, use an approved console or request administrator setup.

After startup, query both `/admin/identity` endpoints and confirm new PID/startup time, expected build ID, `disk_matches_startup=true`, `protocol_version`, Scene assertion version, and matching workflow/catalog hashes. Confirm `GET /queue` reports zero running/pending and inspect `/admin/preflight` for active/unknown job IDs. Then call the read-only MCP `preflight_scene_route` with a Scene intent. A `PASS` proves route construction without GPU submission; it does not prove image quality. Do not resume Real Mini as part of service maintenance.

## Legacy migration boundary

The currently running old PIDs do not expose these endpoints. New code cannot drain, authenticate, or gracefully stop them. The discovered startup helpers are not Windows services or scheduled tasks, and the legacy Bridge launcher creates a hidden process. If the original visible Workbench console exists, `Ctrl+C` is the only identified normal console stop. For an orphaned hidden legacy process with no console/owner and no shutdown endpoint, there is no scoped graceful-stop operation in this project. Do not use Task Manager “End task” or a substitute process-kill command. Arrange a separately approved maintenance window and a supported Windows host/console shutdown path; verify no live Comfy jobs and no active requests first. Windows-wide restart is not a safe scoped substitute because it also affects Director 8790/8791 and ComfyUI.

Legacy unknown jobs are preserved as UNKNOWN. In particular `f6fb1d9d-640e-4b46-936c-c9e27149a889` must be explicitly acknowledged for maintenance and must never be auto-resubmitted. Acknowledgement is an audit statement, not a terminal job result.

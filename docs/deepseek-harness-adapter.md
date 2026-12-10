# DeepSeek Harness instances

Administrators can provision Harness 0.2.2-rc.5 for an existing active campus-uis
identity in the single-instance creation form. Build the pinned runtime on the
executor's Docker host before provisioning. This downloads Node and npm packages
and creates a local image.

```sh
docker build -t openclaw-manager/deepseek-harness:0.2.2-rc.5 templates/deepseek-harness
```

The runtime runs as UID/GID 1000 on its own tenant network. Provisioning checks
that the image exists before creating data directories, then waits for the
separate gateway container to exchange its launch token with the Harness listener. The executor and Docker daemon must
share OPENCLAW_PUBLIC_DIR at the same absolute path. State (including model
credentials) and workspace files live under instances/deepseek-harness/<public_id>/
in state/ and workspace/. Retained deletion removes the container and preserves
both directories; restore uses the same image and directories.

Keep the pinned RC image for restores and for profile preparation. The adapter runs
the profile initializer as UID 1000 in that image, with only the instance's state
mounted and networking disabled. The model ID comes from config/model-providers.env
(same provider-prefix removal as OpenClaw). The application reaches model-proxy over
its tenant network with an instance token and model allowlist. Upstream keys stay
at the proxy. Deletion revokes the token and restore issues a replacement.

Fresh profiles open the platform model and the persistent /workspace after the
preview notice. Users can add personal providers and create or switch directories.
Starting an existing instance prepares missing defaults and reloads a running
application once. Existing provider entries, explicit model choices and workspace
history are preserved. The managed Web profile disables the optional
`ui-settings-account` plugin. The sidebar opens Settings directly, including
Models for personal API keys. Existing instances apply this change on their next
start or restart. UIS authorizes access to the owning instance; conversations
persist in its state directory independently of a DeepSeek account.

## Failed provisioning

Duplicate instance IDs and duplicate names within an owner's product return a
conflict response. Failed Harness instances have a dedicated cleanup action. The admin instance list
returns the cleanup capability so the UI can display this action.
Cleanup tolerates an absent container, removes the failed metadata record, and
releases its instance ID. The UUID-based state and workspace directories remain
on disk for recovery; a new instance receives new directories. A Docker failure
other than an absent container prevents metadata cleanup.

## User access

New instances open at `https://PUBLIC_HOST:<allocated-port>/`. The adapter uses
the existing instance port allocator and publishes a per-instance Nginx TLS
listener on the tenant network. It forwards root-relative plugin pages, assets,
API calls and WebSockets to the Harness gateway. The raw Harness port stays private.
Use the same PUBLIC_HOST as the Manager portal so its UIS cookie reaches the
gateway. Rebuild the pinned Harness image before provisioning and deploy
manager-control, manager-executor and manager-executor-api together. The
executor needs the nginx:alpine image and NGINX_CERTS_DIR on the Docker host.
Permit the configured instance port range from the intended client networks.

Existing instances with no allocated port retain their shared-port path during
the pilot. Start and restart preserve each instance's entry mode. The gateway checks the expected
Host and Origin, calls the existing instance authorization service for every
HTTP request and WebSocket handshake, and permits only an active campus-uis
session belonging to the instance owner. Administrator roles and instance
membership alone do not grant Harness access. Anonymous GET requests return to
the Manager login flow with the instance ID as the return target.

The application and a read-only gateway run as separate containers. The application
never receives the Manager browser cookie. Only the gateway joins instance-auth-net.
The shared gateway-auth directory carries the application launch token; it is
mounted read-only in the gateway and is retained with instance data.
The gateway exchanges the process launch token server-side and forwards its
Harness cookie internally. Manager credentials and Harness cookies are never
forwarded to the browser as part of this exchange. The gateway requires
same-origin Origin headers for writes and upgrades, drops incoming authorization
and Manager identity headers, and disables response caching. Browser storage is
isolated by origin for dedicated ports. Legacy paths share one origin.

## Maintain legacy path instances

Deploy the updated Manager control, executor, executor API, admin web and
instance-auth-proxy services through `scripts/deploy_services.sh`. This refreshes
the Manager Nginx include. Rebuild the Harness image using the command above.

Then select **启动** or **重启** for each existing Harness instance. These lifecycle
actions automatically prepare the path ingress and persist the access URL.
Legacy containers are stopped and renamed while replacement containers start with the
same state and workspace mounts. A failed replacement restores the previous
container. Successful completion persists the relative access URL and enables
the user portal button. Successful start and restart leave both application and gateway running.

Restart and legacy migration briefly interrupt the target instance. Keep the previous image
and back up instance state before rollout. Reverting only the Manager changes
does not restore an upgraded runtime. Restore its previous image and network
configuration as part of rollback.

## Validation

```sh
docker run --rm --read-only --network none --tmpfs /tmp -v "$PWD:/repo:ro" \
  --entrypoint node openclaw-manager/deepseek-harness:0.2.2-rc.5 \
  --test /repo/tests/test_harness_managed_defaults.cjs
node --test tests/test_harness_gateway.mjs
python3 -m unittest tests.test_deepseek_harness_adapter tests.test_manager_control_api
```

The Node test binds local ports 3080 and 3081. Validate real campus login, logout,
a second campus user's denial, and a saved session through the production HTTPS
entry after rollout.

Failed readiness checks return redacted application and gateway logs before rollback.
The Harness user list reads runtime status from the executor, matching the admin list.

The image explicitly copies the launcher and gateway scripts with mode 0644 so
UID 1000 and UID 65534 can read them regardless of build-context permissions.
If an existing image reports EACCES for either /opt/harness-*.mjs script, rebuild
the image from this Dockerfile, then start the instance again.


## File upload limits on port 30015

The Harness chat binary file endpoint accepts up to 100 MiB per request, including
PDF attachments. The user portal file endpoint allows a 101 MiB multipart body
for a 100 MiB file. The executor API enforces the file limit; an explicit
`MANAGER_UPLOAD_MAX_BYTES` can impose a lower limit. The portal continues to
require the product's file upload capability.

Deploy manager-executor and manager-executor-api and apply the updated Manager
Nginx template through the normal service deployment. Start or restart existing
Harness instances to regenerate their per-instance ingress files.

## Move one existing path instance to a dedicated HTTPS port

Run the administrator command inside manager-executor with the repository mounted
at /opt/openclaw-manager. Supply the existing instance UUID. The default is a
read-only preflight of the metadata, live containers, mounts and local images.

```sh
docker exec openclaw-manager-executor python /opt/openclaw-manager/scripts/migrate_harness_port.py INSTANCE_UUID
```

Schedule downtime and keep a separate backup of the instance data. Allow disk space
for another copy of /home/node. Append `--apply` to stop the two path containers,
copy their application's current home (including Git credentials and dotfiles),
and start replacements with the original UUID, state, workspace and model configuration.
The executor serializes job claims during the cutover; other running instances continue serving.
The original containers remain stopped under the suffix -path-backup. The new
home is mounted from node-home inside the instance data directory on subsequent launches.

Open the instance from the management page with the owner's UIS session and check
the new HTTPS origin, an existing conversation, and Git Graph in an existing repo.
Ensure the assigned port is reachable from the user's network. Keep the stopped
containers until acceptance. If cutover fails, the command attempts to restore
the original containers and route. After an interruption or a failed acceptance
check, use the same command with `--recover` while the originals are retained.
Recovery restores the original home in the old container and retains the copied
home under node-home-recovered-* for reconciliation. State and workspace are shared
across cutover and recovery. Run recovery before further lifecycle changes.

Administrators can change the default model of a running Harness instance from
the instance list with **设置模型**, or through the existing model-provider batch
operation. Enter the model ID authorized upstream for Model Proxy. A matching
provider prefix is optional. The job adds the model to the instance allowlist,
saves it as the default in the web profile and restarts the instance, interrupting
active turns. Personal providers and credentials remain available.

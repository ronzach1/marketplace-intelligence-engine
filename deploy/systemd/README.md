# Linux service example

The service and its profile are generic deployment templates. Choose your own install paths, service user and policies. The CI suite checks source behavior with fixtures and an isolated network namespace. Qualification for the service privileges, credentials, and SSH setup belongs on the operator's host.

- Put a reviewed checkout at `/opt/marketplace-engine`, create its Python virtual environment, and install PowerShell 7.4 or later. Create the unprivileged `marketplace-engine` service account. Keep code and config write access with administrators.
- Copy the profile example to `/etc/marketplace-engine/profile.json` and configure the scanner as described in [live setup](../../docs/live-setup.md). The profile defaults to `live: false` and `publish: false`. An authorized operator must explicitly enable each capability. For publication, put the intended workbook ID in the private profile and install the optional Sheets dependencies.
- Install the unit and provision encrypted credentials with `systemd-creds` for your deployment. Set file access for the service account through systemd. Use the optional Google drop-in for units that publish, and install the retry-only override for `marketplace-engine@retry-publication.service`; the override clears inherited marketplace credentials and loads Google credentials alone.
- Start fixed operations as an administrator, for example `systemctl start marketplace-engine@complete-scan.service`. The app uses a shared state lock, sanitized receipts, and a separate publication outbox. Analyze the unit configuration with `systemd-analyze verify` on the target distribution.
- The desktop protocol is optional. Use a dedicated restricted SSH operator, a forced command that invokes `python3 -I -B /opt/marketplace-engine/app/deploy/job_trigger.py operator`, and the fixed command policy in the sudoers example reviewed with `visudo`. Grant the operator read access to sanitized receipt files only. Keep the private scanner state and credentials out of the SSH account. The trigger allows a fixed operation list and leaves Complete Scan starts under administrator control.

### Restrict the SSH session

For the dedicated operator's key, use `restrict,command="..."` in `authorized_keys`. For example, place these options before the operator's public key:

```text
restrict,command="/usr/bin/python3 -I -B /opt/marketplace-engine/app/deploy/job_trigger.py operator" <operator public key>
```

OpenSSH `restrict` disables TCP, agent and X11 forwarding, PTY allocation, and user RC execution. For defense in depth, apply a `Match User scanner-operator` block with `DisableForwarding yes`, `PermitTTY no`, and `PermitUserRC no`. Require public-key authentication for the dedicated account and keep its authorized-keys file under administrator control. The forced command and sudo rules should reference root-owned code and allow only the fixed service operations. Validate the effective OpenSSH configuration and sudoers before enabling the account. [OpenSSH authorized-keys options](https://man.openbsd.org/sshd.8) · [OpenSSH server directives](https://man.openbsd.org/sshd_config.5)

The deployment examples were reviewed against the fixture-qualified command allowlist. Live host configuration and access testing are operator tasks.

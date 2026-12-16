# Windows operator desktop

The portable Windows Forms client displays scanner receipts, starts permitted jobs and opens a configured workbook. Test the interface locally with `& '.\Wholesale Scanner.cmd' -LayoutCheck`. Fixture mode needs no SSH alias, key file, workbook or network access.

For an operator deployment, copy `desktop-config.example.json` to `desktop-config.json` and `ssh_config.example` to `ssh_config`. Set your own `ssh_target`, private identity path, and workbook identifier. Configure your server alias and supply a verified local `known_hosts` file. The example requires strict host key checking. The SSH key, `known_hosts`, and operating configuration stay outside Git. The server requires the restricted trigger in the [Linux service guide](../deploy/systemd/README.md).

The desktop exposes the service protocol. Complete Scan starts are administrator-controlled. The workbook opens in the operator's browser using their existing Google access.

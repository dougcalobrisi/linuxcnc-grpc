---
title: "Server configuration"
weight: 30
movedAnchors:
  auto-start-with-linuxcnc: "server/autostart/"
  method-1-hal-file: "server/autostart/#method-1-hal-file"
  method-2-dedicated-hal-file: "server/autostart/#method-2-dedicated-hal-file"
  method-3-systemd-service: "server/autostart/#method-3-systemd-service"
  starting-before-linuxcnc: "server/lifecycle/#starting-before-linuxcnc"
  what-happens-when-linuxcnc-stops: "server/lifecycle/#what-happens-when-linuxcnc-stops"
  when-the-server-finds-its-linuxcnc-gone: "server/lifecycle/#when-the-server-finds-its-linuxcnc-gone"
  a-linuxcnc-task-that-does-not-respond: "server/unresponsive-task/#a-task-that-does-not-answer-commands"
  a-task-stopped-while-it-holds-the-status: "server/unresponsive-task/#a-task-stopped-while-it-holds-the-status"
  stops-go-first: "guides/stops/"
  what-the-server-does: "guides/stops/#a-stop-takes-the-next-turn"
  what-the-server-cannot-do: "guides/stops/#what-the-server-cannot-do"
  network-configuration: "#network"
  binding-to-specific-interface: "#command-line-options"
  environment-variables: "#nc-files-directory"
  recommended-localhost-plus-an-ssh-tunnel: "#recommended-localhost-and-an-ssh-tunnel"
  production-security: "#security-considerations"
  tls-configuration-advanced: "#other-networks"
  command-and-error-semantics: "guides/commands/"
  sendcommand-returns-when-the-command-is-dispatched: "guides/commands/#sendcommand-answers-when-the-command-is-dispatched"
  rcs_error-from-sendcommand: "guides/commands/#rcs_error-from-sendcommand"
  the-response-serial-is-the-servers-not-linuxcncs: "guides/commands/#the-response-serial-is-the-servers-not-linuxcncs"
  linuxcnc_serial-identifies-the-command-to-linuxcnc: "guides/commands/#linuxcnc_serial-identifies-the-command-to-linuxcnc"
  waitcomplete: "guides/commands/#waitcomplete"
  error-messages-and-the-gui: "guides/error-messages/"
  somebody-has-to-read-the-queue: "guides/error-messages/#somebody-has-to-read-the-queue"
  the-modes: "guides/error-messages/#the-modes"
  what-the-server-reads-from-the-ini-file: "guides/error-messages/#what-the-server-reads-from-the-ini-file"
  which-to-use: "guides/error-messages/#which-to-use"
  log-levels: "#logging"
  log-format: "#logging"
  connection-handling: "server/lifecycle/#reconnection"
  reconnection: "server/lifecycle/#reconnection"
  health-service: "server/lifecycle/#health-service"
  thread-pool: "server/limits/#thread-pool"
  troubleshooting: "server/troubleshooting/"
  rpcs-return-unavailable-linuxcnc-is-not-running: "server/troubleshooting/#unavailable-reason-not-connected"
  address-already-in-use: "server/troubleshooting/#address-already-in-use"
  connection-refused-from-client: "server/troubleshooting/#connection-refused-from-a-client"
  debug-mode: "server/troubleshooting/#more-detail-in-the-log"
  performance-tuning: "server/limits/"
  streaming-intervals: "server/limits/#stream-intervals"
---

The server runs on the LinuxCNC machine and serves `LinuxCNCService` and `HalService` over gRPC.

> [!WARNING]
> The server has no authentication and no TLS. Anyone who can reach the port can command the
> machine: jog it, start the spindle, run or upload a program. Bind to `127.0.0.1` and reach it
> through an SSH tunnel, or use `--host 0.0.0.0` only on a trusted, isolated LAN. Without
> `--host` the server listens on all interfaces, so pass `--host` every time. See
> [Security considerations](#security-considerations).

## Requirements {#requirements}

- Linux with LinuxCNC 2.9 or newer. LinuxCNC does not have to be running when the server starts.
- Python 3.10 or newer.

On LinuxCNC 2.8 and older the `hal` module lacks `get_info_pins`, `get_info_signals` and
`get_info_params`, and the server exits at start with status 1 and this log message:

```text
LinuxCNC 2.9 or newer is required: this LinuxCNC's hal module has no get_info_pins, get_info_signals or get_info_params (LinuxCNC 2.8 and older)
```

The server also needs `linuxcnc.command().serial`. A `linuxcnc` module without it makes the
server exit with status 1 when it connects, logging:

```text
LinuxCNC 2.9 or newer is required: this LinuxCNC's Python module has no command.serial
```

## Installation {#installation}

Install the server into a virtual environment that can see LinuxCNC's Python modules, as
[Server setup](../get-started/server-setup.md#install) shows:

```bash
sudo apt install python3-venv
python3 -m venv --system-site-packages ~/linuxcnc-grpc-venv
~/linuxcnc-grpc-venv/bin/pip install linuxcnc-grpc
```

That page also covers pipx and why a plain `pip install` fails on Debian 12 and 13. The
commands on these pages run `linuxcnc-grpc`: activate the venv first, or give the full path
`~/linuxcnc-grpc-venv/bin/linuxcnc-grpc`. The `python -m linuxcnc_grpc.server` form needs the
venv install.

## Basic usage

```bash
linuxcnc-grpc --host 127.0.0.1 --port 50051
```

Or run it as a Python module:

```bash
~/linuxcnc-grpc-venv/bin/python -m linuxcnc_grpc.server --host 127.0.0.1 --port 50051
```

Start it before or after LinuxCNC; either order works (see
[Starting before LinuxCNC](lifecycle.md#starting-before-linuxcnc)). To start it with LinuxCNC
or at boot, see [Auto-start](autostart.md).

## Command-line options

| Option | Default | Description |
|---|---|---|
| `--host` | `0.0.0.0` | The address to bind to; use `127.0.0.1` (see [Security considerations](#security-considerations)). |
| `--port` | `50051` | The port to listen on. |
| `--nc-files` | `$LINUXCNC_NC_FILES`, else `/home/linuxcnc/linuxcnc/nc_files` | The NC files directory (see [below](#nc-files-directory)). |
| `--error-channel` | `auto` | When to read LinuxCNC's error channel: `auto`, `on-demand`, `always` or `off` (see [Error messages and the GUI](../guides/error-messages.md)). |
| `--require-linuxcnc` | off | Exit with an error if LinuxCNC is not running at startup (see [Starting before LinuxCNC](lifecycle.md#starting-before-linuxcnc)). |
| `--status-read-timeout SECONDS\|off` | `0.1` | How long a status or error read waits, 0.01 to 3600 seconds or `off` (see [A task stopped while it holds the status](unresponsive-task.md#a-task-stopped-while-it-holds-the-status)). |
| `--in-process-commands` | off | Send commands from the server's own process instead of its command helper (see [A LinuxCNC task that does not respond](unresponsive-task.md)). |
| `--debug` | off | Log at DEBUG level (see [Logging](#logging)). |

## Network

### Firewall {#firewall}

With `--host 127.0.0.1` and an SSH tunnel no port needs opening: clients come in through SSH.

On a trusted LAN where the server binds to a LAN address, open the port only to the clients that
need it, never to everyone. These rules admit one client at `192.168.1.50`; they keep others out
only if the firewall denies incoming connections by default (UFW's default, a firewalld zone
that does not allow the port) or, for iptables, with the `DROP` rule after the `ACCEPT`:

```bash
# UFW (Ubuntu)
sudo ufw allow from 192.168.1.50 to any port 50051 proto tcp

# firewalld (Fedora/CentOS)
sudo firewall-cmd --permanent --add-rich-rule='rule family="ipv4" source address="192.168.1.50" port port="50051" protocol="tcp" accept'
sudo firewall-cmd --reload

# iptables
sudo iptables -A INPUT -p tcp -s 192.168.1.50 --dport 50051 -j ACCEPT
sudo iptables -A INPUT -p tcp --dport 50051 -j DROP
```

iptables rules are lost on reboot unless you save them, for example with `iptables-persistent`
(`sudo netfilter-persistent save`).

## NC files directory {#nc-files-directory}

The file RPCs (`UploadFile`, `ListFiles`, `ReadFile`, `DeleteFile`, `ResolveFile`) and the
program open command work only inside one directory. The server takes it from `--nc-files`,
then from the `LINUXCNC_NC_FILES` environment variable, then uses
`/home/linuxcnc/linuxcnc/nc_files`.

```bash
linuxcnc-grpc --host 127.0.0.1 --nc-files /home/user/nc_programs
```

In a systemd unit, set the variable with `Environment=LINUXCNC_NC_FILES=/home/user/nc_programs`.

A name that leads outside the directory, such as `../../etc/passwd`, gets `INVALID_ARGUMENT`.
The server resolves symbolic links before it checks, and a name that runs into a symbolic link
loop also gets `INVALID_ARGUMENT`.

## Security considerations {#security-considerations}

The server has no authentication and no encryption. Every RPC is open to anyone who can connect
to the port, including motion, spindle, program and file-upload commands.

The physical E-stop is in hardware and does not depend on the server. Keep it within reach
whenever a client can move the machine.

### Recommended: localhost and an SSH tunnel

Bind the server to localhost on the LinuxCNC machine:

```bash
linuxcnc-grpc --host 127.0.0.1 --port 50051
```

Open a tunnel from each client machine and point the client at `localhost:50051`:

```bash
ssh -N -L 127.0.0.1:50051:127.0.0.1:50051 user@cnc-machine
```

SSH supplies the authentication and encryption the server lacks, and no firewall port needs
opening.

### Trusted LAN only

Bind to `0.0.0.0` or a LAN address only on a network where you trust every device, such as an
isolated machine network. Restrict the port to the clients that need it (see
[Firewall](#firewall)). Never expose the port to the internet or to a shared network.

### Other networks

The packaged server (`linuxcnc-grpc`, `create_server()`) has no TLS or authentication:
`create_server()` takes no credentials or interceptors and always binds an insecure port. The
servicer classes are public, so a program of your own can register them in its own
`grpc.server`; securing that setup is up to you. It then also lacks `create_server()`'s thread
pools, its waiting for LinuxCNC and its check for a LinuxCNC that has gone; see
[Embedding the server](embedding.md).

To reach the packaged server over a network you do not trust, bind it to `127.0.0.1` and put
something in front of it that authenticates clients:

- An SSH tunnel, as above.
- A VPN that only the machine's clients can join. Bind the server to the VPN interface's address
  and let the firewall admit only VPN peers to the port.
- A TLS-terminating proxy such as stunnel or Envoy on the same machine, forwarding to
  `127.0.0.1:50051`. Encryption alone lets anyone in, so configure the proxy to require client
  certificates.

## Logging {#logging}

At INFO, the default, the server logs connection events and one line for each command it sends
to LinuxCNC, with its main values. For an MDI command that line has the full command text, and
for an operator message the message text.

`--debug` adds one line per RPC with the method name and, for most RPCs, one with the main
request fields (command type, file name, query pattern). It logs no responses. It also logs the
full text of every MDI command when it arrives, including one the server then rejects.

```bash
linuxcnc-grpc --host 127.0.0.1 --debug
```

Each line has the form `YYYY-MM-DD HH:MM:SS [LEVEL] logger: message`:

```text
2024-01-15 10:30:45 [INFO] linuxcnc_grpc.server: Server configured; binding 127.0.0.1:50051
```

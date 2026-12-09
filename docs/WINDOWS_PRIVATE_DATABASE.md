# Windows PostgreSQL setup

Every Windows install or upgrade starts LightHouse in basic mode. This mode
provides system, desktop, and research capabilities and keeps state until the
background service restarts. With a model API configured, the terminal can
handle AI-assisted tasks in basic mode. PostgreSQL enables durable
conversations and memory, the Agent Bus, and other database-backed features.
The installer preserves any saved PostgreSQL connection and its data so you
can choose to reconnect after an upgrade.

Run `lh database status` or `/database` in the terminal to check the active
backend and setup options. A successful selection stays active across
ordinary LightHouse restarts. Running the Windows installer again starts the
service in basic mode.

## Set up private PostgreSQL

```powershell
lh database install
```

The command prepares a private cluster and switches the default local service
to it once setup succeeds. It uses PostgreSQL 16 command-line
tools already installed on the computer or obtains them through WinGet. The
cluster lives under `%USERPROFILE%\.lighthouse\postgres\data` by default.
It listens on loopback starting at port 55432 and uses a generated LightHouse
credential. The current-user scheduled task starts the application, which
starts the configured private cluster as needed. Private configuration and
data are preserved if a PostgreSQL setup attempt needs to be retried.

## Reconnect to saved PostgreSQL

```powershell
lh database install --existing
```

This command re-enables the PostgreSQL connection saved by an earlier
LightHouse setup, including a previously configured private cluster.

## Configure external PostgreSQL

To use an existing PostgreSQL database, supply its connection URL through
the `LIGHTHOUSE_DATABASE_URL` environment variable and run the following command.

```powershell
lh database install --external
```

Use a database intended for LightHouse. The configured user needs permission
to create and update the LightHouse schema.

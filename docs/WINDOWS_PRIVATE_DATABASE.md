# Windows PostgreSQL setup

New Windows installations can run LightHouse without a PostgreSQL server.
With a model API configured, the terminal can handle AI-assisted tasks using
system, desktop, and research capabilities. State in basic mode lasts until
the background service restarts. PostgreSQL enables durable conversations and
memory, the Agent Bus, and other database-backed features. Upgrades preserve
existing PostgreSQL connections and data.

```powershell
lh database status
lh database install
```

The second command prepares a private cluster and switches the default local
service to it once setup succeeds. The command uses PostgreSQL 16 command-line
tools already installed on the computer or obtains them through WinGet. The
cluster lives under `%USERPROFILE%\.lighthouse\postgres\data` by default.
It listens on loopback starting at port 55432 and uses a generated LightHouse
credential. The current-user scheduled task starts the application, which
starts the configured private cluster as needed. Private configuration and
data are preserved if a PostgreSQL setup attempt needs to be retried.

To use an existing PostgreSQL database, supply its connection URL through
the `LIGHTHOUSE_DATABASE_URL` environment variable and run the following command.

```powershell
lh database install --external
```

Use a database intended for LightHouse. The configured user needs permission
to create and update the LightHouse schema.

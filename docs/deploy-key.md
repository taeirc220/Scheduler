# Read-only deploy key for the instructor's PC

The instructor has no GitHub account. His PC gets a **read-only SSH deploy key** instead, so
`git clone`/`fetch` work without any login. One key per installed PC; it can only read this one
repo, never push.

## 1. Generate a key pair (on the instructor's PC, once, during setup)

```powershell
ssh-keygen -t ed25519 -f "$env:USERPROFILE\.ssh\scheduler_deploy_key" -N '""' -C "scheduler-deploy-$(hostname)"
```

This writes two files: `scheduler_deploy_key` (private, stays on this PC) and
`scheduler_deploy_key.pub` (public, goes to GitHub).

## 2. Add the public key to GitHub as a Deploy Key

On github.com, from your own account (not the instructor's -- he has none):

1. Open the repo -> **Settings** -> **Deploy keys** -> **Add deploy key**.
2. Title: something identifying the PC, e.g. `instructor-pc`.
3. Key: paste the contents of `scheduler_deploy_key.pub`.
4. Leave **Allow write access** unchecked -- read-only.
5. Save.

## 3. Point an SSH host alias at it

Add this to `%USERPROFILE%\.ssh\config` on the instructor's PC (create the file if it doesn't
exist):

```
Host github-scheduler-deploy
    HostName github.com
    User git
    IdentityFile ~/.ssh/scheduler_deploy_key
    IdentitiesOnly yes
```

This alias is what `setup_scheduler.ps1`'s default `-RepoUrl` expects:
`git@github-scheduler-deploy:taeirc220/Scheduler.git`. Using an alias (instead of the plain
`github.com` host) means this key is only ever offered for this one repo, even if other GitHub
keys exist on the machine later.

## 4. Verify before running setup

```powershell
ssh -T git@github-scheduler-deploy
```

GitHub replies with something like `Hi taeirc220/Scheduler! You've successfully authenticated,
but GitHub does not provide shell access.` -- that confirms the key works. Then run
`setup_scheduler.ps1` (see INSTALL.md).

## Revoking access later

Delete the deploy key from the repo's **Settings -> Deploy keys** on github.com at any time; the
PC will simply stop being able to `git fetch` on the next launch (surfaced as a Hebrew error by
`start_scheduler.ps1`, not a crash -- it keeps running the last checked-out version).

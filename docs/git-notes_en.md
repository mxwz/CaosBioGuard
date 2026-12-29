# Git from Zero to One: A Complete Tutorial

> Written for the CaosBioGuard project but applicable to any Git repository.
> This tutorial uses `origin` as the remote name (the usual Git convention); **this repository's actual remote name is `main`**, so replace `origin` with `main` when using it here (see part 15).

[**简体中文**](git-notes.md) | [**English**](git-notes_en.md)

---

## Contents

1. [Core concepts (understand before you type)](#1-core-concepts-understand-before-you-type)
2. [Installation and configuration](#2-installation-and-configuration)
3. [Creating repositories and cloning](#3-creating-repositories-and-cloning)
4. [Daily workflow: commit, push, pull](#4-daily-workflow-commit-push-pull)
5. [Branch management](#5-branch-management)
6. [Undoing and reverting](#6-undoing-and-reverting)
7. [Resolving merge conflicts](#7-resolving-merge-conflicts)
8. [Rebase](#8-rebase)
9. [Stash](#9-stash)
10. [Tags](#10-tags)
11. [Rewriting history](#11-rewriting-history)
12. [Remotes and collaboration](#12-remotes-and-collaboration)
13. [Inspecting history and troubleshooting](#13-inspecting-history-and-troubleshooting)
14. [Safety net: recovering lost commits](#14-safety-net-recovering-lost-commits)
15. [Notes for this repository](#15-notes-for-this-repository)
16. [Cheat sheet](#16-cheat-sheet)

---

## 1. Core concepts (understand before you type)

### 1.1 What Git is

Git is a **distributed version control system**: it snapshots every change to the project files, so you can return to any historical state, create parallel branches and collaborate — and every copy is complete.

### 1.2 The three areas (most important)

Your changes pass through three areas:

```
Working directory        Staging area          Local repository        Remote
(files on disk)  ──git add──▶  (to commit)  ──git commit──▶  (history)  ──git push──▶  (GitHub)
    ▲                        ▲                     ▲
    └──── git restore        └── git restore --staged
```

- **Working directory**: the files you actually see on disk.
- **Staging area (index)**: the changes placed by `git add`, ready to commit.
- **Local repository**: the permanent history snapshots created by `git commit`.
- **Remote**: the repository on GitHub.

> Remember this diagram; every "undo" below revolves around it.

### 1.3 Commits and snapshots

Each `git commit` saves **a snapshot of the whole project** (unchanged files are reused via pointers, not stored twice) and generates a unique SHA-1 hash ID such as `0316c1a`. That ID is the commit's identity.

### 1.4 HEAD and branch pointers

- **HEAD**: points at "where you are now", usually a branch.
- **Branch**: essentially just a **movable pointer to a commit**. Creating a branch is extremely cheap — it just creates a pointer.

```
                        HEAD
                          │
main ──▶ 0316c1a ◀── 68d0ed1 ◀── a59eac2 ◀── 4b0607d
```

Above: both `main` and `dev` point at `0316c1a`, and HEAD points at `main`.

### 1.5 Why branches matter

They let you develop, experiment and fix things in parallel without disturbing the mainline, then merge back when done.

---

## 2. Installation and configuration

### 2.1 Verify the installation

```bash
git --version        # a version number means it is installed
```

### 2.2 Configure your identity (attached to every commit)

```bash
git config --global user.name  "Your Name"
git config --global user.email "your@email.com"
```

> `--global` applies to all repositories; drop it to apply to the current repository only.

### 2.3 Line endings (recommended on Windows)

```bash
git config --global core.autocrlf true
```

Windows uses `CRLF` and Linux/Mac use `LF`; this lets Git convert automatically and avoids cross-platform conflicts.

### 2.4 Inspect configuration

```bash
git config --list              # list all configuration
git config user.email          # query one key
```

### 2.5 GPG commit signing (already configured in this repository)

See part 15, "Notes for this repository".

---

## 3. Creating repositories and cloning

### 3.1 Creating a repository from scratch

```bash
cd your-project-dir
git init                       # initialise, creating the .git directory
git add .
git commit -m "init: initialise project"
git remote add origin <repo-url>
git push -u origin main        # first push and set upstream
```

### 3.2 Cloning an existing repository

```bash
git clone <repo-url>            # clone into a same-named folder here
git clone <repo-url> custom-name  # clone into a specific directory
```

Cloning creates an `origin` remote, a default branch and the tracking relationship automatically.

### 3.3 Checking status

```bash
git status                     # full status
git status --short             # condensed, one line per file
```

---

## 4. Daily workflow: commit, push, pull

### 4.1 The complete commit flow

```bash
git status                     # 1. see what changed
git add <file>                 # 2. stage the files to commit (by name, to avoid adding sensitive files)
git status                     # 3. confirm the staged content
git commit -m "description"    # 4. commit
git push                       # 5. push to the tracked remote branch
```

Common `add` variants:

```bash
git add <file1> <file2>        # stage specific files
git add <dir>/                 # stage a whole directory
git add -A                     # stage everything (including deletions and additions)
git add .                      # stage all changes in the current directory
```

> When only tracked files changed you can do it in one step: `git commit -am "description"` (adds and commits automatically).

### 4.2 Commit message convention (recommended)

Use a "type: description" prefix so the nature of the change is obvious:

```
feat:     new feature
fix:      bug fix
docs:     documentation
chore:    chores (configuration, dependencies)
refactor: refactor (no behaviour change)
test:     tests
```

This repository already uses `chore:` and `docs:` style messages; stay consistent.

### 4.3 Pushing

```bash
git push                        # push to the tracked remote of the current branch
git push <remote> <branch>      # specify remote and branch
git push -u <remote> <branch>   # first push, remember the upstream (arguments optional afterwards)
git push <remote> <local>:<remote>  # cross-branch push (e.g. main to dev/0.1.3)
```

### 4.4 Fetching and updating

```bash
git fetch                       # download remote updates only, no local changes (safe)
git pull                        # download + merge
git pull --rebase               # download + rebase (linear history, recommended)
git fetch --prune               # download and clean up deleted remote branches
```

> Recommended habit: `git fetch` first to see what changed, then decide between `pull` and `rebase`.

### 4.5 .gitignore

List files/directories you do not want tracked, one per line:

```
edge.ini            # ignore a specific file (edge.ini/cloud.ini are ignored by default here)
sideUI/dd/          # ignore a whole directory
*.db                # wildcard to ignore a class of files
```

> Note: `.gitignore` only affects **untracked** files. A tracked file must first be removed with `git rm --cached` (see part 11).
>
> **Special `docs/` whitelist rule in this repository (common pitfall)**: `.gitignore` ignores `docs/*` and then re-includes specific files via `!docs/...`. If you add a formal document or screenshot under `docs/` without adding its `!` rule to `.gitignore`, `git add` can **silently skip** both new files and updates to already-tracked files. Before committing, always run:
> ```bash
> git ls-files -ci --exclude-standard
> ```
> Expected output: **empty (0 lines)**. Add proper `!docs/...` entries for formal docs rather than relying on `git add -f`.

---

## 5. Branch management

### 5.1 Listing branches

```bash
git branch                      # local branches
git branch -a                   # all branches (including remote)
git branch -a -vv               # branches + upstream + ahead/behind
```

### 5.2 Creating and switching branches

```bash
git branch <name>               # create a branch (without switching)
git checkout <name>             # switch branch
git checkout -b <name>          # create and switch
git switch -c <name>            # same, newer syntax (Git 2.23+), preferred
```

### 5.3 Deleting branches

```bash
git branch -d <name>            # delete a merged local branch
git branch -D <name>            # force delete a local branch (even if unmerged)
```

### 5.4 Merging branches

Merging `dev` into the current branch:

```bash
git checkout main               # switch to the target branch first
git merge dev                   # merge dev into main
```

- If `main` has no new commits after `dev` → **fast-forward**: the pointer simply moves forward with no new commit.
- If both sides have new commits → a **merge commit** is created (two parents).

### 5.5 Branch strategy in this repository

- `main`: the stable mainline where daily development happens.
- `dev/0.1.x`: occasional archives of development versions (branches or tags both work).

```bash
# archive a development version
git checkout -b dev/0.1.4       # create an archive branch from current main
git push -u main dev/0.1.4      # push to the remote
git checkout main               # switch straight back to main
```

---

## 6. Undoing and reverting

### 6.1 Choose the command by "which stage the change is in"

| Scenario | Command | Notes |
|---|---|---|
| Discard unstaged changes to a file | `git restore <file>` | Changes are lost, unrecoverable |
| Discard all unstaged changes | `git restore .` | Same, use with care |
| Unstage | `git restore --staged <file>` | Changes return to the working directory, not lost |
| Undo the last commit, keep changes staged | `git reset --soft HEAD~1` | Commit gone, changes stay |
| Undo the last commit, keep changes in the working directory | `git reset HEAD~1` | `--mixed` is the default |
| Undo the last commit, discard everything | `git reset --hard HEAD~1` | Commit and changes gone, dangerous |
| Amend the last commit | `git commit --amend` | Add files or change the message |
| Revert a pushed commit (safe) | `git revert <commit>` | Creates a reverse commit, no history rewrite |
| Revert a pushed commit (dangerous) | `git reset --hard <commit>` then `git push --force` | Rewrites history, affects collaborators |

### 6.2 The three reset modes

`git reset` moves the current branch pointer; the difference is whether the working directory and staging area are kept:

| Mode | Pointer | Staging area | Working directory | Use |
|---|---|---|---|---|
| `--soft` | moves back | kept | kept | Only undo the commit, keep all changes |
| `--mixed` (default) | moves back | cleared | kept | Undo commit and staging, changes stay in the working directory |
| `--hard` | moves back | cleared | cleared | Return completely to a state, discard everything |

> Mnemonic: `--soft` keeps changes staged; `--mixed` keeps them in the working directory; `--hard` discards all.

### 6.3 revert vs reset

- **revert**: creates a "reverse commit" that cancels the target commit, preserving history → **for pushed commits**.
- **reset**: moves the pointer back, rewriting history → **only for local, unpushed commits**.

```bash
git revert 0316c1a              # create a new commit cancelling 0316c1a
git reset --hard 68d0ed1        # move the pointer back to 68d0ed1, later commits disappear
```

### 6.4 Amending the last commit

```bash
git add the-forgotten-file
git commit --amend             # add the forgotten file to the last commit
git commit --amend -m "new message" # change only the message
```

> `--amend` rewrites the commit ID; if already pushed you need `git push --force`.

---

## 7. Resolving merge conflicts

### 7.1 How conflicts arise

When two branches **change the same place in the same file**, Git cannot decide which to keep and reports a conflict for you to resolve.

### 7.2 Detecting conflicts

```bash
git merge dev
# output: CONFLICT (content): Merge conflict in <file>
git status
# shows: both modified: <file>
```

### 7.3 Conflict marker meaning

The conflicted file contains:

```
<<<<<<< HEAD
content from the current branch (main)
=======
content from the branch being merged (dev)
>>>>>>> dev
```

### 7.4 Resolution steps

1. Open the conflicted file and find the `<<<<<<<` / `=======` / `>>>>>>>` markers;
2. Edit by hand, **keeping what you want and deleting the markers themselves**;
3. Save the file;
4. Mark it resolved:
   ```bash
   git add <file>
   ```
5. Complete the merge:
   ```bash
   git commit          # without -m this opens an editor with the default merge message
   # or
   git commit -m "merge: resolve conflicts merging dev"
   ```

### 7.5 Aborting the merge

```bash
git merge --abort              # return to the pre-merge state
```

### 7.6 Reducing conflicts

- Run `git pull --rebase` before committing to stay in sync with the remote;
- Commit and merge in small, frequent increments rather than large spanning merges.

---

## 8. Rebase

### 8.1 rebase versus merge

- **merge**: joins two branches, producing a merge commit and a forked history.
- **rebase**: moves the current branch's commits onto the tip of the target branch, producing a **straight line**.

```
merge result:            rebase result:
  * merge commit           main ─▶ * c'
  |\                              │
  | * dev                        * b'
  * main  *                       │
  |/                              * a'
  * base                     base ─▶ *
```

### 8.2 Basic rebase

```bash
git checkout dev
git rebase main               # move dev's commits onto main's tip
```

Result: `dev`'s history becomes linear, based on the latest `main`.

### 8.3 Interactive rebase (tidying history)

```bash
git rebase -i HEAD~3          # tidy the last 3 commits
git rebase -i <commit>        # tidy everything after that commit
```

An editor opens with one line per commit; change the leading command word:

| Command | Meaning |
|---|---|
| `pick` | keep the commit (default) |
| `reword` | keep it but change the message |
| `edit` | keep it but stop so you can change content |
| `squash` | squash into the previous commit (keep the message) |
| `fixup` | squash into the previous commit (discard the message) |
| `drop` | delete the commit |

### 8.4 Common scenarios

**Squashing several small commits into one:**

```bash
git rebase -i HEAD~3
# change the last two lines from pick to squash (or fixup), save and exit
```

**Editing an older commit message:**

```bash
git rebase -i HEAD~3
# change the target line from pick to reword, save, then edit each message
```

### 8.5 The golden rule (remember it)

> **Never rebase a branch that has been pushed to a shared repository and may have been pulled by others.**

Rebase rewrites commit IDs, which derails anyone working from the old history. Rebase only your own, unpushed branches.

---

## 9. Stash

Use it when "I'm halfway through a change, need to switch branches temporarily, and don't want to commit yet":

```bash
git stash                       # stash current changes (working directory becomes clean)
git stash list                  # list stashes
git stash pop                   # restore the latest stash (and remove it from the list)
git stash apply                 # restore without removing
git stash drop                  # delete the latest stash
git stash save "note"           # stash with a note
```

---

## 10. Tags

Tags mark important points (such as releases) and are "read-only snapshots".

### 10.1 Creating tags

```bash
git tag v1.0.0                          # lightweight tag (just a pointer)
git tag -a v1.0.0 -m "release notes"    # annotated tag (author, time, message), recommended
git tag -a v1.0.0 <commit> -m "..."     # tag an older commit
```

### 10.2 Listing, pushing and deleting

```bash
git tag                         # list all tags
git show v1.0.0                 # show tag details

git push origin v1.0.0          # push a single tag
git push origin --tags          # push all tags

git tag -d v1.0.0               # delete a local tag
git push origin :refs/tags/v1.0.0   # delete a remote tag
```

---

## 11. Rewriting history

### 11.1 Amending the last commit

```bash
git commit --amend              # see 6.4
```

### 11.2 Rewriting with rebase -i

See 8.3: squash, reword and drop historical commits.

### 11.3 Untracking a file (keeping the local file)

For files generated at runtime (such as `records.db`); affects only the future, not history:

```bash
git ls-files | grep '\.db$'            # find tracked db files
git rm --cached sideUI/dd/records.db   # untrack (--cached only touches the index, not the local file)
git status --short                     # shows D  sideUI/dd/records.db (the local file remains)
git commit -m "chore: stop tracking records.db"
git push

# verify
git ls-files sideUI/dd/                # empty = no longer tracked
git check-ignore -v sideUI/dd/records.db   # matching .gitignore = ignored from now on
```

### 11.4 Removing a file from history entirely (filter-repo)

For deleting a file from **all historical commits** (such as a leaked `config.ini`). Approach: **mirror clone → rewrite → force push**, never touching your working directory.

```bash
# 0) install the tool (once)
python -m pip install git-filter-repo
git filter-repo --version

# 1) mirror clone (bare, with all branches and tags)
git clone --mirror git@github.com:mxwz/CaosBioGuard.git _clean_mirror.git

# 2) enter the mirror and inspect
cd _clean_mirror.git
git remote -v                      # confirm the remote is named origin
git show-ref                       # list all branches / tags / PR refs

# 3) the core step: remove config.ini from all history
git filter-repo --path config.ini --invert-paths
#   --path config.ini : the target file
#   --invert-paths    : invert, i.e. "delete this path" rather than "keep only this path"

# 4) verify it is gone
git rev-list --all --objects | grep config.ini   # no output = cleared
git log --all --oneline -- config.ini            # no output = cleared

# 5) delete GitHub's PR refs (read-only refs that block a --mirror push)
git update-ref -d refs/pull/2/head
git update-ref -d refs/pull/3/head

# 6) force push to overwrite the remote (destructive; rewrites GitHub history)
git push --mirror git@github.com:mxwz/CaosBioGuard.git
```

> `--mirror` overwrites every remote ref to match the local mirror (including deleting branches that no longer exist remotely).
> Before running it, make sure anything you are cleaning up has been revoked (e.g. old keys).

### 11.5 Syncing the local working repository (after the force push)

After a force push the local branch still points at the old history, so fetch the new history and reset:

```powershell
# 1) back up sensitive files (reset --hard deletes them from the working directory)
Copy-Item config.ini "$env:TEMP\config.ini.bak"

# 2) fetch the new history
git fetch main --prune --tags --force

# 3) inspect the divergence
git branch -a -vv
git log --graph --oneline --all

# 4) reset local branches to the new history
git reset --hard main/dev/0.1.3
git branch -f main refs/remotes/main/main

# 5) restore the backup
Copy-Item "$env:TEMP\config.ini.bak" config.ini

# 6) clean up leftover local old objects
git reflog expire --expire=now --all
git gc --prune=now --aggressive

# 7) final verification
git rev-list --all --objects | grep config.ini   # empty = clean
git check-ignore -v config.ini
```

---

## 12. Remotes and collaboration

### 12.1 Viewing and managing remotes

```bash
git remote -v                    # show remote URLs
git remote add origin <url>      # add a remote
git remote remove origin         # remove a remote
git remote rename origin main    # rename a remote
```

### 12.2 The difference between fetch, pull and push

| Command | Effect | Changes local files? |
|---|---|---|
| `git fetch` | Downloads remote updates into local refs | No |
| `git pull` | fetch + merge | Yes |
| `git push` | Uploads local commits to the remote | No |

### 12.3 Remote branches and tracking

```bash
git branch -a -vv                # which remote branch each local branch tracks
git push -u origin <branch>       # first push and set upstream
git branch --set-upstream-to=origin/<branch>   # set tracking manually
```

### 12.4 Deleting a remote branch

```bash
git push origin --delete <branch>   # delete a remote branch
git push origin :<branch>           # older syntax, equivalent
```

---

## 13. Inspecting history and troubleshooting

### 13.1 log

```bash
git log                              # full log
git log --oneline                    # one line per commit
git log --oneline --graph --all      # commit graph (most intuitive)
git log --oneline -10                # the last 10
git log --all --oneline -- <file>    # history of one file
git log -p <file>                    # change-by-change diff for a file
git log --author="name"              # filter by author
```

### 13.2 diff

```bash
git diff                       # working directory vs staging (unstaged changes)
git diff --staged              # staging vs last commit (staged changes)
git diff <commit1> <commit2>   # difference between two commits
git diff <file>                # changes in one file
git diff --stat                # just which files and how many lines
```

### 13.3 show and blame

```bash
git show <commit>              # full content of a commit
git show <commit>:<file>       # a file's content at a commit
git blame <file>               # line by line: who changed it in which commit
```

---

## 14. Safety net (recovering lost commits)

### 14.1 reflog (the lifesaver)

`git reflog` records **every movement of HEAD** (including history removed by reset, rebase or amend). Even if `reset --hard` deleted a commit, you can recover it:

```bash
git reflog                     # list HEAD movements
git reflog <branch>            # movements of one branch
# once you find the target commit ID:
git reset --hard <lost-commit>
git checkout -b recovered-branch <lost-commit>
```

> Unless `git gc` has run, almost any "lost" commit can be recovered with reflog.

### 14.2 Cleaning up

```bash
git reflog expire --expire=now --all   # expire all reflogs immediately (clean residue)
git gc --prune=now --aggressive        # garbage collect, physically deleting unreferenced objects
```

---

## 15. Notes for this repository

1. **The remote is named `main`, not `origin`**: `git remote -v` shows the remote name is `main`, so fetch with `git fetch main`, and remote refs look like `main/main`, `main/dev/0.1.3`. Replace every `origin` in this tutorial with `main`.

2. **The local branch `main` has the same name as the remote `main`**: some commands warn `refname 'main' is ambiguous`. Disambiguate with fully qualified refs:
   - remote: `refs/remotes/main/main`
   - local: `refs/heads/main`

3. **GPG commit signing is enabled**: every `git commit` is signed automatically; the configuration is:

   ```bash
   git config gpg.program "F:/GnuPG/bin/gpg.exe"
   git config user.signingkey FD3B17135D9F9A5A
   git config commit.gpgsign true
   git config user.email "you@example.com"   # must match the GPG UID for GitHub to show Verified
   ```

4. **Never commit sensitive files**: `edge.ini`, `cloud.ini` (holding `encryptionkey`, sync `secret`, DB passwords) and `web_admin/.env` are already in `.gitignore`. Always run `git status` before committing to confirm no sensitive file slipped in.

---

## 16. Cheat sheet

### Commit / push / pull

```bash
git status                              # status
git add <file>                          # stage
git commit -m "description"             # commit
git commit -am "description"            # stage + commit (tracked files)
git push                                # push to the tracked remote
git push -u origin <branch>             # first push
git pull --rebase                       # fetch and rebase
git fetch                               # download only
```

### Branches / tags

```bash
git branch                              # list local branches
git branch -a -vv                       # all branches + tracking
git checkout -b <name>                  # create and switch
git switch -c <name>                    # create and switch (new syntax)
git merge <branch>                      # merge
git rebase <branch>                     # rebase
git branch -d <name>                    # delete a local branch
git tag -a v1.0.0 -m "notes"            # annotated tag
git push origin --tags                  # push tags
```

### Undo

```bash
git restore <file>                      # discard unstaged changes
git restore --staged <file>             # unstage
git reset --soft HEAD~1                 # undo commit, keep changes staged
git reset HEAD~1                        # undo commit, keep changes in the working directory
git reset --hard HEAD~1                 # undo commit, discard everything
git commit --amend                      # amend the last commit
git revert <commit>                     # safely revert a pushed commit
```

### Inspect / troubleshoot

```bash
git log --oneline --graph --all         # commit graph
git log --all --oneline -- <file>       # history of a file
git diff                                # unstaged changes
git diff --staged                       # staged changes
git show <commit>                       # show a commit
git blame <file>                        # line-by-line provenance
git reflog                              # recover lost commits
```

### Rewriting history (advanced)

```bash
git rm --cached <file>                  # untrack (keep the local file)
git filter-repo --path <file> --invert-paths   # delete a file from all history
git rebase -i HEAD~N                    # interactively tidy the last N commits
```

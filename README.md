# gh-pacman-repo

Builds Arch Linux packages from PKGBUILDs in containers and publishes them as a pacman repository in a GitHub
repository's releases (`repo-x86_64`, `repo-aarch64`). It has two parts:

- `archrepo`, a command-line tool that plans, builds and publishes, locally or in CI;
- reusable GitHub workflows that run it: nightly builds in parallel jobs, then a publish.

## Setting up a repository

1. Create a GitHub repository with your recipes in `packages/<id>/` (a `PKGBUILD` and its `.SRCINFO`) and a
   `packages.toml` listing them:

   ```toml
   [repo]
   name = "myrepo"     # the pacman repo: myrepo.db
   arch = ["x86_64"]   # default architectures

   [packages]
   foo = {}            # packages/foo
   bar-git = { prune = true }
   ```

2. Add `.github/workflows/build.yml`:

   ```yaml
   name: Build and publish
   on:
     schedule:
       - cron: '0 2 * * *'
     workflow_dispatch:
       inputs:
         packages:
           description: Package ids (empty for everything the releases lack)
           default: ''
         rebuild:
           type: boolean
           default: false
   permissions:
     contents: write
   jobs:
     build:
       uses: nikarh/gh-pacman-repo/.github/workflows/build.yml@v1
       with:
         packages: ${{ inputs.packages }}
         rebuild: ${{ inputs.rebuild || false }}
       secrets: inherit
   ```

3. To sign packages and the database, create a key (`gpg --full-generate-key`) and set the repository secrets
   `PACMAN_GPG_PRIVATE_KEY_B64` (`gpg --export-secret-keys --armor <KEY_ID> | base64 -w0`), `PACMAN_GPG_KEY_ID` and,
   if the key has one, `PACMAN_GPG_PASSPHRASE`. Without them nothing is signed.

4. Run the workflow, then add the repository to `/etc/pacman.conf`:

   ```ini
   [myrepo]
   Server = https://github.com/<owner>/<repo>/releases/download/repo-$arch
   ```

   and trust the key: `pacman-key --add <public key>`, `pacman-key --lsign-key <KEY_ID>`.

A full example: [nikarh/arch-repo](https://github.com/nikarh/arch-repo).

## `packages.toml`

Every package is a key of `[packages]`, its recipe is `packages/<id>`, with a table of options (`{}` for none):

- `arch`: architectures to build for (`x86_64`, `aarch64`), instead of `repo.arch`. An architecture the PKGBUILD's
  `arch=()` excludes is skipped.
- `prune`: publishing a new version deletes the package's older files from the release.
- `heavy`: a long compile; in CI it gets a job of its own.
- `debug`: keep makepkg's `-debug` split packages.

Recipes may not depend on or run `bun`, `node`, `npm`, `pnpm` or `yarn`.

## How a build is decided

- A package builds when the release lacks the version in its `.SRCINFO`. A VCS package (one with `pkgver()`) builds
  when its git sources moved past the commits its published version was built from (recorded in the release's
  `state.json`).
- Other packages of the repository it depends on are built first when they need it, otherwise installed from the
  release.
- A published version is not replaced: a rebuild needs a new `pkgrel`, or `replace`.
- Signed sources are verified against the recipe's `validpgpkeys`.

## `archrepo`

Needs Python 3.11+ and Docker or Podman. Install it with `uv tool install git+https://github.com/nikarh/gh-pacman-repo`
(or `pipx install`), then run it in the repository:

```bash
archrepo plan                      # what needs building
archrepo build -j 4                # build it, four packages at once, into dist/<arch>/
archrepo build --rebuild foo       # build foo even though its version is published
archrepo validate --srcinfo        # check packages.toml and the recipes
archrepo publish --dry-run         # what publishing dist/ would change (needs a GitHub token: GH_TOKEN or gh)
archrepo remove foo                # take a package out of the releases
```

`publish` and `remove` read the release, sign with the key from the environment (`GPG_PRIVATE_KEY_B64`, `GPG_KEY_ID`,
`GPG_PASSPHRASE`, as the secrets above) and upload, in one go. With `--stage DIR` they only read from GitHub and
prepare the changes in `DIR/<arch>/` (a `plan.json` and its files, the new database included); with `--signed` the
plan lists the files to sign. `archrepo apply DIR --signatures SIGS` then uploads them with `SIGS/<arch>/<file>.sig`
and makes the deletions, and refuses if the release changed since it was staged. The workflows run the steps in jobs
of their own.

Building the other architecture locally runs under qemu (`qemu-user-static-binfmt`).

## Workflows

All take `tool-ref`, the gh-pacman-repo version to run (default `v1`), and the signing secrets above.

| Workflow | Inputs |
|---|---|
| `build.yml` | `packages`, `rebuild`, `replace` (rebuild and publish over the published files), `publish` (false: dry run), `max-jobs` (default 18) |
| `validate.yml` | `srcinfo` (default true: also check every `.SRCINFO`) |
| `remove.yml` | `packages`: names to take out of the releases |

The calling workflow needs `permissions: contents: write` for `build.yml` and `remove.yml`.

`build.yml` and `remove.yml` publish in jobs that each hold one credential at most, so that the tools never meet the
key or a token that can write: `Prepare the release changes` (a read-only token) decides and runs `repo-add` in an
Arch container; `Sign` (the key, no token) signs what it lists with gpg; `Publish` (`contents: write`, no key) uploads
and deletes. `Signing key` only checks the secrets are set. Every action they use is pinned to a commit.

## License

GPL-3.0, see [LICENSE](./LICENSE).

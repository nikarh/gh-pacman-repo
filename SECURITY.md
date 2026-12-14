# Security

gh-pacman-repo builds recipes in containers and publishes the result, signed, to a repository's releases. Security
issues are ways to get around that:

- a recipe or one of its sources reaching beyond its build container: the runner, the host, other builds, or the
  GitHub token and signing key (only the publish job has them);
- getting `archrepo` to publish, sign, replace or delete release files other than the packages that were built, or
  to sign a database that does not match them;
- a source passing although its checksum or its signature (`validpgpkeys`) does not match;
- injecting commands into the reusable workflows through their inputs, package names or file names.

The packages a repository builds, and the recipes it chooses to trust, are its own concern.

Please report issues privately, through
[GitHub's vulnerability reporting](https://github.com/nikarh/gh-pacman-repo/security/advisories/new), not in a public
issue.

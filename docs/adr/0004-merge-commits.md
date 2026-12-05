# Pull requests are merged with a merge commit

Pull requests into `main` are merged with a merge commit, not squashed or rebased, so
every commit of a branch lands on `main` and the history shows each step as it was
reviewed. Each commit must therefore be a complete, meaningful step with a
Conventional Commits subject; fixes are folded into the commit they correct
(`git commit --fixup`, then an autosquash rebase) before review.

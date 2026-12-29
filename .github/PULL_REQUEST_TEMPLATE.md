## Summary
Briefly describe what this PR changes and why.

## Related Issue
Closes #

## Verification
- [ ] `python3 -m unittest discover -s tests` passes
- [ ] `bash -n install.sh` passes (if installer touched)
- [ ] `node --check skydyve/extension/skydyve-bridge@mo3-labs/*.js` passes (if extension touched)
- [ ] Zero external pip dependencies added to core Skydyve
- [ ] Respects `zOrderPolicy: "background"`, user input priority, and silent accessibility (never toggles `ScreenReaderEnabled`)
- [ ] Tests stay isolated (no writes to live `~/.local/share/skydyve/`)
- [ ] Docs (`README.md` / `SKILL.md` / `CONTRIBUTING.md`) updated if behavior changed

## Test Output
Paste a short summary of the tests and any live checks you ran.

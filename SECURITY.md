# Security policy

Report a vulnerability privately through GitHub's private vulnerability reporting on this
repository (Security tab, "Report a vulnerability"). Do not open a public issue for it.

Supported versions: the latest 0.x release and `main`.

togi launches agent trials that run code. Its sealing tiers reduce what a trial can read and
write; they are not a security boundary against a hostile model or case author. A trial's process
also has network access; only the shell commands of a Claude Code trial's agent run without it. The
stricter `block` tier in the contract is planned, and `togi run` refuses it today. Run untrusted
cases only on a disposable machine that holds no credentials you care about.

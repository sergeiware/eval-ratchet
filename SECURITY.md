# Security policy

Report a vulnerability privately through GitHub's private vulnerability reporting on this
repository (Security tab, "Report a vulnerability"). Do not open a public issue for it.

Supported versions: the latest 0.x release and `main`.

togi launches agent trials that run code. Its sealing tiers reduce what a trial can read and
write; they are not a security boundary against a hostile model or case author. Run untrusted cases
only at the `block` tier, on a machine whose credentials you can afford to rotate.

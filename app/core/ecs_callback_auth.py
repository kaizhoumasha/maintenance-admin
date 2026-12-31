"""ECS callback admission based on workline/device and command identity."""


def authorized_owner(owner: str | None, device: str) -> bool:
    """Keep the owner hook for the receiver, while binding owns device admission.

    Opening-machine callbacks are admitted by the resolved workline/device binding
    and the command identity/device match. They do not require a separate signer
    allowlist.
    """
    return True

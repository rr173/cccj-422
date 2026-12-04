"""Wire a complete simulated world with separate state directories."""

from __future__ import annotations

import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional

from . import protocol as p
from .clock import Clock
from .ed25519 import KeyPair
from .issuer import Issuer
from .locker import Locker
from .network import SimLink
from .payment import Payment
from .verifier import Verifier


@dataclass
class World:
    root: Path
    clock: Clock
    issuer_key: KeyPair
    verifier_key: KeyPair
    locker_keys: Dict[str, KeyPair]
    payment: Payment
    issuer: Issuer
    verifier: Verifier
    lockers: Dict[str, Locker]
    links: Dict[str, SimLink] = field(default_factory=dict)

    def locker_dir(self, locker_id: str) -> Path:
        suffix = "a" if locker_id == p.LOCKER_A else "b"
        return self.root / "lockers" / f"locker-{suffix}"

    def restart_locker(self, locker_id: str) -> Locker:
        """Simulate a locker system restart: reload all facts from disk."""
        new_locker = Locker.restart(
            locker_id,
            self.locker_dir(locker_id),
            self.issuer_key.public_hex,
            self.verifier_key.public_hex,
            self.clock,
            link=self.links.get(locker_id),
        )
        self.lockers[locker_id] = new_locker
        return new_locker

    def all_lockers(self):
        return [self.lockers[p.LOCKER_A], self.lockers[p.LOCKER_B]]


def build_world(root: Optional[str | Path] = None, week: int = 1) -> World:
    """Create all parties, keys and durable state under ``root``.

    If ``root`` is None a fresh temporary directory is created (the path is
    available as ``world.root``).
    """
    root = Path(root) if root is not None else Path(
        tempfile.mkdtemp(prefix="anonlocker_world_")
    )
    root.mkdir(parents=True, exist_ok=True)

    clock = Clock(week=week)

    issuer_key = KeyPair.generate()
    verifier_key = KeyPair.generate()
    locker_keys = {
        p.LOCKER_A: KeyPair.generate(),
        p.LOCKER_B: KeyPair.generate(),
    }
    locker_pubkeys = {
        lid: kp.public_hex for lid, kp in locker_keys.items()
    }

    payment = Payment(root / "payment", locker_pubkeys, clock)
    issuer = Issuer(root / "issuer", issuer_key, payment, locker_pubkeys, clock)
    verifier = Verifier(root / "verifier", issuer_key.public_hex,
                        verifier_key, locker_pubkeys, clock)
    issuer.attach_verifier(verifier)

    links = {
        p.LOCKER_A: SimLink(f"link-{p.LOCKER_A}->issuer"),
        p.LOCKER_B: SimLink(f"link-{p.LOCKER_B}->issuer"),
    }
    lockers = {
        p.LOCKER_A: Locker(
            p.LOCKER_A, root / "lockers" / "locker-a", locker_keys[p.LOCKER_A],
            issuer_key.public_hex, verifier_key.public_hex, clock,
            link=links[p.LOCKER_A],
        ),
        p.LOCKER_B: Locker(
            p.LOCKER_B, root / "lockers" / "locker-b", locker_keys[p.LOCKER_B],
            issuer_key.public_hex, verifier_key.public_hex, clock,
            link=links[p.LOCKER_B],
        ),
    }

    return World(
        root=root,
        clock=clock,
        issuer_key=issuer_key,
        verifier_key=verifier_key,
        locker_keys=locker_keys,
        payment=payment,
        issuer=issuer,
        verifier=verifier,
        lockers=lockers,
        links=links,
    )

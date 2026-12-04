"""Wire a complete simulated world with separate state directories."""

from __future__ import annotations

import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional

from . import protocol as p
from .clock import Clock
from .ed25519 import KeyPair
from .exchange import ExchangeService
from .issuer import Issuer
from .locker import Locker
from .network import SimLink
from .payment import Payment
from .recall import RecallService
from .reservation import ReservationService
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
    exchange: ExchangeService
    links: Dict[str, SimLink] = field(default_factory=dict)
    reservation: Optional[ReservationService] = None
    recall: Optional[RecallService] = None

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
        # Re-attach the exchange supervision hook to the restarted cabinet.
        new_locker.exchange = self.exchange
        # Re-attach the reservation/备货 hook as well.
        new_locker.reservation = self.reservation
        # Re-attach the recall coordinator.
        new_locker.recall = self.recall
        if self.recall is not None:
            self.recall.lockers[locker_id] = new_locker
        return new_locker

    def restart_exchange(self) -> ExchangeService:
        """Simulate an exchange-service restart: reload all state from disk."""
        new_exchange = ExchangeService.restart(
            self.exchange.dir, self.issuer_key.public_hex,
            self.clock, issuer=self.issuer,
        )
        self.exchange = new_exchange
        new_exchange.recall = self.recall
        for locker in self.all_lockers():
            locker.exchange = new_exchange
        if self.recall is not None:
            self.recall.exchange = new_exchange
        return new_exchange

    def restart_reservation(self) -> ReservationService:
        """Simulate the reservation backend restart: reload all state from disk."""
        new_reservation = ReservationService.restart(
            self.reservation.dir, self.issuer_key.public_hex,
            self.clock, verifier=self.verifier,
        )
        self.reservation = new_reservation
        new_reservation.recall = self.recall
        self.issuer.reservation = new_reservation
        for locker in self.all_lockers():
            locker.reservation = new_reservation
        if self.recall is not None:
            self.recall.reservation = new_reservation
        # Converge any prepared-pickup/return windows with durable cabinet WALs.
        new_reservation.reconcile_with_lockers(self.all_lockers())
        return new_reservation

    def restart_recall(self) -> RecallService:
        """Simulate the recall backend restart: reload all state from disk."""
        new_recall = RecallService.restart(
            self.recall.dir, self.issuer_key.public_hex, self.clock,
        )
        self.recall = new_recall
        new_recall.attach(
            issuer=self.issuer, exchange=self.exchange,
            reservation=self.reservation, lockers=self.lockers,
        )
        self.issuer.recall = new_recall
        self.exchange.recall = new_recall
        self.reservation.recall = new_recall
        for locker in self.all_lockers():
            locker.recall = new_recall
        # Converge recall projections with durable cabinet RECALL_REPLACE WALs.
        new_recall.reconcile_with_lockers()
        return new_recall

    def enable_reservation(self, locker_ids: Optional[list[str]] = None) -> ReservationService:
        """Turn on reservation pickup / walk-in stock gating at the libraries.

        The reservation service is always assembled; until a library is enabled
        its borrow/return flow keeps the legacy behaviour exactly.
        """
        ids = list(locker_ids or p.LOCKER_IDS)
        for locker_id in ids:
            self.lockers[locker_id].reservation = self.reservation
            self.reservation.set_library_enabled(locker_id, True)
        return self.reservation

    def enable_exchange(self, locker_ids: Optional[list[str]] = None) -> ExchangeService:
        """Turn on the exchange return-item check at the given libraries.

        The exchange service itself is always assembled; until a library is
        enabled its return flow keeps the legacy behaviour exactly.
        """
        ids = list(locker_ids or p.LOCKER_IDS)
        for locker_id in ids:
            self.lockers[locker_id].exchange = self.exchange
            self.exchange.set_library_enabled(locker_id, True)
        return self.exchange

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

    exchange_key = KeyPair.generate()
    exchange = ExchangeService(
        root / "exchange", exchange_key, issuer_key.public_hex, clock,
        issuer=issuer,
    )

    reservation_key = KeyPair.generate()
    reservation = ReservationService(
        root / "reservation", reservation_key, issuer_key.public_hex, clock,
        verifier=verifier,
    )
    # The Issuer cancellation path releases the student's live reservations.
    issuer.reservation = reservation

    # Recall-by-item coordinator (always assembled; pilot scope is the two
    # cabinets with exchange + reservation enabled).
    recall_key = KeyPair.generate()
    recall = RecallService(
        root / "recall", recall_key, issuer_key.public_hex, clock,
    )
    issuer.recall = recall
    exchange.recall = recall
    reservation.recall = recall

    links = {
        p.LOCKER_A: SimLink(f"link-{p.LOCKER_A}->issuer"),
        p.LOCKER_B: SimLink(f"link-{p.LOCKER_B}->issuer"),
    }
    lockers = {
        p.LOCKER_A: Locker(
            p.LOCKER_A, root / "lockers" / "locker-a", locker_keys[p.LOCKER_A],
            issuer_key.public_hex, verifier_key.public_hex, clock,
            link=links[p.LOCKER_A], exchange=exchange,
            reservation=reservation, recall=recall,
        ),
        p.LOCKER_B: Locker(
            p.LOCKER_B, root / "lockers" / "locker-b", locker_keys[p.LOCKER_B],
            issuer_key.public_hex, verifier_key.public_hex, clock,
            link=links[p.LOCKER_B], exchange=exchange,
            reservation=reservation, recall=recall,
        ),
    }

    # The recall service drives the other backends through duck-typed refs.
    recall.attach(issuer=issuer, exchange=exchange,
                  reservation=reservation, lockers=lockers)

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
        exchange=exchange,
        links=links,
        reservation=reservation,
        recall=recall,
    )

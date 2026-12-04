"""Student-side simulation actor.

The student is the only party that holds the original anonymous ticket and
the payment token.  The student drives the wallet flows: pay deposit, fetch
weekly credential from the desk, present the ticket at a locker, bring the
return receipt to Payment for refund, and request deposit cancellation.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from . import protocol as p


class Student:
    def __init__(self, student_id: str, world: Any, name: Optional[str] = None):
        self.student_id = student_id
        self.world = world
        self.name = name
        self.credentials: list = []  # sealed credential envelopes, oldest first
        self._tokens: Dict[str, str] = {}  # deposit_id -> payment token
        self.latest_deposit_id: Optional[str] = None
        world.issuer.enroll_student(student_id, name=name)

    # ------------------------------------------------------------ money
    def pay_deposit(self, amount: int = 100, week: Optional[int] = None) -> Dict[str, Any]:
        result = self.world.payment.pay_deposit(
            self.student_id, amount=amount,
            week=week if week is not None else self.world.clock.week,
        )
        if result.get("ok"):
            self._tokens[result["deposit"]["deposit_id"]] = result["payment_token"]
            self.latest_deposit_id = result["deposit"]["deposit_id"]
        return result

    def latest_payment_token(self) -> Optional[str]:
        if self.latest_deposit_id:
            return self._tokens.get(self.latest_deposit_id)
        return None

    def refund_with_receipt(self, receipt: Dict[str, Any],
                            payment_token: Optional[str] = None) -> Dict[str, Any]:
        token = payment_token or self.latest_payment_token()
        return self.world.payment.refund_for_return(
            self.student_id, token or "", receipt
        )

    def cancel_deposit(self) -> Dict[str, Any]:
        return self.world.issuer.cancel_student(self.student_id)

    # ---------------------------------------------------------- credentials
    def fetch_weekly_credential(self) -> Dict[str, Any]:
        result = self.world.issuer.issue_credential(self.student_id)
        if result.get("ok"):
            self.credentials.append(result["credential"])
        return result

    def credential_at(self, index: int = -1) -> Dict[str, Any]:
        return self.credentials[index]

    # ------------------------------------------------------------- lockers
    def borrow_at(self, locker: Any, credential: Optional[Dict[str, Any]] = None,
                  barrier: Optional[Any] = None) -> Dict[str, Any]:
        cred = credential if credential is not None else self.credentials[-1]
        return locker.borrow(cred, self.world.verifier, self.world.issuer,
                             barrier=barrier)

    def return_at(self, locker: Any, credential: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        cred = credential if credential is not None else self.credentials[-1]
        return locker.return_item(cred, self.world.issuer)

    # ------------------------------------------------------------- exchange
    # Thin wallet over the world's ExchangeService backend (the unified
    # ``call`` entry).  The student authenticates with their own weekly
    # credential envelope; the service never sees their real student id.
    def _exchange_credential(self, credential: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        return credential if credential is not None else self.credentials[-1]

    def exchange_call(self, request: Dict[str, Any]) -> Dict[str, Any]:
        return self.world.exchange.call(request)

    def register_exchange_intent(self, want_categories: list, request_id: str,
                                 credential: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.world.exchange.call({
            "op": "register_intent",
            "request_id": request_id,
            "credential": self._exchange_credential(credential),
            "want_categories": list(want_categories),
        })

    def withdraw_exchange_intent(self, request_id: str,
                                 credential: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.world.exchange.call({
            "op": "withdraw_intent",
            "request_id": request_id,
            "credential": self._exchange_credential(credential),
        })

    def reregister_exchange_intent(self, want_categories: list, request_id: str,
                                    credential: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.world.exchange.call({
            "op": "reregister_intent",
            "request_id": request_id,
            "credential": self._exchange_credential(credential),
            "want_categories": list(want_categories),
        })

    def confirm_exchange_plan(self, plan_id: str, request_id: str,
                              credential: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.world.exchange.call({
            "op": "confirm_plan",
            "request_id": request_id,
            "credential": self._exchange_credential(credential),
            "plan_id": plan_id,
        })

    def exchange_view(self, credential: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.world.exchange.call({
            "op": "my_view",
            "credential": self._exchange_credential(credential),
        })

    def get_exchange_plan(self, plan_id: str,
                          credential: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.world.exchange.call({
            "op": "get_plan",
            "credential": self._exchange_credential(credential),
            "plan_id": plan_id,
        })

    def return_exchanged_at(self, locker: Any, presented_item_id: str,
                            request_id: Optional[str] = None,
                            credential: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Return the physical item currently in hand after a swap.

        The exchange-enabled cabinet checks ``presented_item_id`` against the
        borrowing's current due item in the existing return flow.
        """
        cred = self._exchange_credential(credential)
        return locker.return_item(
            cred, self.world.issuer,
            presented_item_id=presented_item_id,
            request_id=request_id,
        )

    # ----------------------------------------------------------- reservation
    def reservation_call(self, request: Dict[str, Any]) -> Dict[str, Any]:
        return self.world.reservation.call(request)

    def reserve_instrument(self, locker_id: str, category: str, slot: int,
                           request_id: str,
                           credential: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Book one category at one cabinet for one future pickup slot."""
        return self.world.reservation.call({
            "op": "create_reservation",
            "request_id": request_id,
            "credential": self._exchange_credential(credential),
            "locker_id": locker_id,
            "category": category,
            "slot": slot,
        })

    def cancel_reservation(self, request_id: str,
                          order_id: Optional[str] = None,
                          credential: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.world.reservation.call({
            "op": "cancel_reservation",
            "request_id": request_id,
            "credential": self._exchange_credential(credential),
            "order_id": order_id,
        })

    def my_reservations(self, credential: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.world.reservation.call({
            "op": "my_view",
            "credential": self._exchange_credential(credential),
        })

    def get_reservation(self, order_id: str,
                        credential: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.world.reservation.call({
            "op": "get_order",
            "credential": self._exchange_credential(credential),
            "order_id": order_id,
        })

    def pickup_reserved_at(self, locker: Any, order_id: str, request_id: str,
                           credential: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Fulfil the reservation at the agreed cabinet via the cabinet endpoint.

        Goes through the locker's reserved-pickup flow: pre-claim stock check,
        Verifier tag CAS (anti-double-claim), simulated opening and signed WAL.
        """
        cred = self._exchange_credential(credential)
        return locker.reserved_pickup(
            cred, order_id, self.world.verifier, self.world.issuer,
            request_id=request_id,
        )

    def walkin_borrow_at(self, locker: Any, category: Optional[str] = None,
                         credential: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Cancel-then-walk-in path at a reservation-enabled pilot cabinet."""
        cred = self._exchange_credential(credential)
        return locker.borrow(
            cred, self.world.verifier, self.world.issuer, category=category,
        )

    # -------------------------------------------------------------- recall
    def recall_call(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Direct call to the recall backend's unified ``call`` entry."""
        return self.world.recall.call(request)

    def recall_query(self, credential: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Query whether THIS credential currently holds a recalled item.

        Works with the original credential from any week (even after week
        rollover or revocation for new issuance); only the Issuer signature is
        checked by the recall service.
        """
        return self.world.recall.call({
            "op": "student_query",
            "credential": self._exchange_credential(credential),
        })

    def register_recall(self, item_id: str, reason: str,
                         request_id: str) -> Dict[str, Any]:
        """School-side convenience (usually called by the teller/school script)."""
        return self.world.recall.call({
            "op": "register_recall",
            "request_id": request_id,
            "item_id": item_id,
            "reason": reason,
        })

    def recall_case(self, recall_id: str) -> Dict[str, Any]:
        return self.world.recall.call({"op": "get_case", "recall_id": recall_id})

    def complete_recall_repair(self, recall_id: str,
                                request_id: str) -> Dict[str, Any]:
        """Teller confirms repair after the item was taken into a cabinet."""
        return self.world.recall.call({
            "op": "complete_repair",
            "request_id": request_id,
            "recall_id": recall_id,
        })

    def recall_replace_at(self, locker: Any, presented_item_id: str,
                           request_id: str,
                           credential: Optional[Dict[str, Any]] = None,
                           recall_id: Optional[str] = None) -> Dict[str, Any]:
        """Hand the recalled faulty item to a pilot cabinet and take a same
        category available replacement (换发).  Goes through the cabinet endpoint
        so the signed RECALL_REPLACE WAL fact is written and reconciled."""
        cred = self._exchange_credential(credential)
        return locker.recall_replace(
            cred, self.world.issuer, presented_item_id,
            request_id=request_id, recall_id=recall_id,
        )

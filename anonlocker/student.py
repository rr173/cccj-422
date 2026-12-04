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
